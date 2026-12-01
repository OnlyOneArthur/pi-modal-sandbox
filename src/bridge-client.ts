import { type ChildProcessWithoutNullStreams, spawn } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { resolvePackageRoot } from "./config.ts";
import type {
	BridgeExecBashParams,
	BridgeExecBashResult,
	BridgeReconfigureParams,
	BridgeStateEvent,
	BridgeStatus,
	BridgeSyncResult,
	BridgeTunnelListResult,
	ModalConfig,
	ModalMode,
	SandboxState,
} from "./types.ts";

interface PendingRequest {
	resolve: (result: unknown) => void;
	reject: (err: Error) => void;
	onOutput?: (chunk: Buffer) => void;
}

export interface ModalBridgeClientOptions {
	packageRoot?: string;
	bridgeBin?: string;
	env?: NodeJS.ProcessEnv;
}

export interface BridgeCallOptions {
	onOutput?: (chunk: Buffer) => void;
	signal?: AbortSignal;
	cancelOnAbort?: boolean;
	timeoutMs?: number;
}

export interface BridgeFsOpOptions {
	signal?: AbortSignal;
	timeoutMs?: number;
}

const DEFAULT_RPC_TIMEOUT_MS = 300_000;
const DEFAULT_FS_OP_TIMEOUT_MS = 120_000;
const STOP_RPC_TIMEOUT_MS = 4_000;
const STOP_PULL_RPC_TIMEOUT_MS = 30_000;
const SIGTERM_GRACE_MS = 2_000;

const VALID_STATES = new Set<SandboxState>([
	"cold",
	"starting",
	"running",
	"hibernating",
	"hibernated",
	"stopping",
	"error",
]);

function normalizeSandboxState(raw: unknown): SandboxState {
	if (typeof raw === "string" && VALID_STATES.has(raw as SandboxState)) {
		return raw as SandboxState;
	}
	return "cold";
}

export class ModalBridgeClient {
	private readonly bridgeBin: string;
	private readonly env: NodeJS.ProcessEnv;
	private proc: ChildProcessWithoutNullStreams | null = null;
	private stdoutBuf = "";
	private stderrTail = "";
	private nextId = 1;
	private readonly pending = new Map<string, PendingRequest>();
	private readonly stateListeners = new Set<(event: BridgeStateEvent) => void>();
	private configuredSignature: string | null = null;
	private lastStatus: BridgeStatus | null = null;
	private configureInFlight: Promise<BridgeStatus> | null = null;
	private configureInFlightSignature: string | null = null;

	constructor(options: ModalBridgeClientOptions = {}) {
		const packageRoot = options.packageRoot ?? resolvePackageRoot();
		this.bridgeBin = options.bridgeBin ?? path.join(packageRoot, "bin", "pi-modal-bridge");
		this.env = options.env ?? process.env;
	}

	getBridgeBin(): string {
		return this.bridgeBin;
	}

	isRunning(): boolean {
		return this.proc !== null && this.proc.exitCode === null && !this.proc.killed;
	}

	onStateEvent(listener: (event: BridgeStateEvent) => void): () => void {
		this.stateListeners.add(listener);
		return () => {
			this.stateListeners.delete(listener);
		};
	}

	private emitState(event: BridgeStateEvent): void {
		if (this.lastStatus) {
			this.lastStatus = {
				...this.lastStatus,
				state: event.state,
				...(event.activity !== undefined ? { activity: event.activity } : {}),
				...(event.cpu !== undefined ? { cpu: event.cpu } : {}),
				...(event.memoryMb !== undefined ? { memoryMb: event.memoryMb } : {}),
				...(event.gpu !== undefined ? { gpu: event.gpu } : {}),
				...(event.ports !== undefined ? { ports: [...event.ports] } : {}),
				...(event.volumes !== undefined ? { volumes: { ...event.volumes } } : {}),
				...(event.tunnels !== undefined ? { tunnels: { ...event.tunnels } } : {}),
				...(event.sandboxId !== undefined ? { sandboxId: event.sandboxId } : {}),
				...(event.snapshotImageId !== undefined ? { snapshotImageId: event.snapshotImageId } : {}),
			};
		}
		for (const listener of this.stateListeners) {
			try {
				listener(event);
			} catch {
				// Never let a UI listener break RPC dispatch.
			}
		}
	}

	private ensureStarted(): void {
		if (this.isRunning()) return;
		if (!fs.existsSync(this.bridgeBin)) {
			throw new Error(
				`pi-modal bridge binary not found at ${this.bridgeBin}. Run /modal doctor to verify installation.`,
			);
		}

		this.stdoutBuf = "";
		this.stderrTail = "";

		const child = spawn(this.bridgeBin, [], {
			stdio: ["pipe", "pipe", "pipe"],
			env: this.env,
		});
		this.proc = child;

		child.stdin.on("error", () => {
			// Swallow EPIPE / broken pipe errors on dead child stdin; write callback or close handles rejection.
		});

		child.stdout.setEncoding("utf-8");
		child.stdout.on("data", (chunk: string) => {
			if (this.proc !== child) return;
			this.stdoutBuf += chunk;
			while (true) {
				const nl = this.stdoutBuf.indexOf("\n");
				if (nl === -1) break;
				const line = this.stdoutBuf.slice(0, nl).trim();
				this.stdoutBuf = this.stdoutBuf.slice(nl + 1);
				if (!line) continue;
				this.handleMessageLine(line);
			}
		});

		child.stderr.setEncoding("utf-8");
		child.stderr.on("data", (chunk: string) => {
			if (this.proc !== child) return;
			this.stderrTail = (this.stderrTail + chunk).slice(-4000);
		});

		child.on("error", (err: Error) => {
			if (this.proc !== child) return;
			this.failAllPending(`Modal bridge failed to spawn: ${err.message}`);
			this.proc = null;
			this.configuredSignature = null;
			this.lastStatus = null;
			this.configureInFlight = null;
			this.configureInFlightSignature = null;
			this.emitState({ event: "state", state: "error", activity: null });
		});

		child.on("close", (code: number | null, signal: NodeJS.Signals | null) => {
			if (this.proc !== child) return;
			const tail = this.stderrTail.trim();
			const detail = tail ? `\n${tail}` : "";
			this.failAllPending(
				`Modal bridge exited unexpectedly (code=${code ?? "null"}, signal=${signal ?? "null"}).${detail}`,
			);
			this.proc = null;
			this.configuredSignature = null;
			this.lastStatus = null;
			this.configureInFlight = null;
			this.configureInFlightSignature = null;
			this.emitState({ event: "state", state: "cold", activity: null, tunnels: {} });
		});
	}

	private failAllPending(reason: string): void {
		for (const [id, entry] of this.pending.entries()) {
			this.pending.delete(id);
			entry.reject(new Error(reason));
		}
	}

	private handleMessageLine(line: string): void {
		let parsed: unknown;
		try {
			parsed = JSON.parse(line);
		} catch {
			return;
		}
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return;
		const msg = parsed as Record<string, unknown>;

		// Async push events
		if (msg.event === "output") {
			const reqId = typeof msg.id === "string" ? msg.id : null;
			if (!reqId) return;
			const entry = this.pending.get(reqId);
			if (!entry?.onOutput) return;
			if (typeof msg.dataB64 === "string") {
				entry.onOutput(Buffer.from(msg.dataB64, "base64"));
			} else if (typeof msg.data === "string") {
				entry.onOutput(Buffer.from(msg.data, "utf-8"));
			}
			return;
		}

		if (msg.event === "state") {
			const stateEvent: BridgeStateEvent = {
				type: "event",
				event: "state",
				state: normalizeSandboxState(msg.state),
				...(msg.activity !== undefined
					? { activity: typeof msg.activity === "string" ? msg.activity : null }
					: {}),
				...(typeof msg.cpu === "number" ? { cpu: msg.cpu } : {}),
				...(typeof msg.memoryMb === "number" ? { memoryMb: msg.memoryMb } : {}),
				...(msg.gpu !== undefined
					? { gpu: typeof msg.gpu === "string" ? msg.gpu : null }
					: {}),
				...(Array.isArray(msg.ports)
					? { ports: msg.ports.filter((p): p is number => typeof p === "number") }
					: {}),
				...(msg.volumes && typeof msg.volumes === "object" && !Array.isArray(msg.volumes)
					? { volumes: msg.volumes as Record<string, string> }
					: {}),
				...(msg.tunnels && typeof msg.tunnels === "object" && !Array.isArray(msg.tunnels)
					? { tunnels: msg.tunnels as Record<string, string> }
					: {}),
				...(msg.sandboxId !== undefined
					? { sandboxId: typeof msg.sandboxId === "string" ? msg.sandboxId : null }
					: {}),
				...(msg.snapshotImageId !== undefined
					? {
							snapshotImageId:
								typeof msg.snapshotImageId === "string" ? msg.snapshotImageId : null,
						}
					: {}),
			};
			this.emitState(stateEvent);
			return;
		}

		// Request/response RPC reply
		const id = typeof msg.id === "string" ? msg.id : null;
		if (!id) return;
		const entry = this.pending.get(id);
		if (!entry) return;
		this.pending.delete(id);

		if (msg.ok === true) {
			entry.resolve(msg.result);
		} else {
			const errMsg =
				typeof msg.error === "string" && msg.error.trim()
					? msg.error
					: "Modal bridge RPC error";
			entry.reject(new Error(errMsg));
		}
	}

	async call<T = Record<string, unknown>>(
		method: string,
		params: Record<string, unknown> = {},
		options?: BridgeCallOptions,
	): Promise<T> {
		if (options?.signal?.aborted) {
			throw new Error("aborted");
		}

		this.ensureStarted();
		const proc = this.proc;
		if (!proc || !proc.stdin.writable) {
			throw new Error("Modal bridge stdin is not writable.");
		}

		const id = `r${this.nextId++}`;
		const payload = `${JSON.stringify({ id, method, params })}\n`;
		const timeoutMs =
			options && "timeoutMs" in options ? options.timeoutMs : DEFAULT_RPC_TIMEOUT_MS;

		return new Promise<T>((resolve, reject) => {
			let settled = false;
			let abortCleanup: (() => void) | undefined;
			let timer: ReturnType<typeof setTimeout> | undefined;

			const cleanup = (): void => {
				if (abortCleanup) {
					abortCleanup();
					abortCleanup = undefined;
				}
				if (timer !== undefined) {
					clearTimeout(timer);
					timer = undefined;
				}
			};

			const settleResolve = (value: unknown): void => {
				if (settled) return;
				settled = true;
				cleanup();
				resolve(value as T);
			};

			const settleReject = (err: Error): void => {
				if (settled) return;
				settled = true;
				this.pending.delete(id);
				cleanup();
				reject(err);
			};

			this.pending.set(id, {
				resolve: settleResolve,
				reject: settleReject,
				onOutput: options?.onOutput,
			});

			if (typeof timeoutMs === "number" && Number.isFinite(timeoutMs) && timeoutMs > 0) {
				timer = setTimeout(() => {
					if (settled) return;
					if (options?.cancelOnAbort && this.isRunning()) {
						void this.cancel(id).catch(() => {});
					}
					settleReject(new Error(`Modal bridge RPC "${method}" timed out after ${timeoutMs}ms.`));
				}, timeoutMs);
				timer.unref();
			}

			if (options?.signal) {
				const onAbort = (): void => {
					if (settled) return;
					if (options.cancelOnAbort && this.isRunning()) {
						void this.cancel(id).catch(() => {});
					}
					settleReject(new Error("aborted"));
				};
				if (options.signal.aborted) {
					onAbort();
					return;
				}
				options.signal.addEventListener("abort", onAbort, { once: true });
				abortCleanup = () => options.signal?.removeEventListener("abort", onAbort);
			}

			proc.stdin.write(payload, (writeErr) => {
				if (writeErr) {
					settleReject(writeErr);
				}
			});
		});
	}

	private buildConfigurePayload(
		cwd: string,
		mode: ModalMode,
		config: ModalConfig,
	): Record<string, unknown> {
		return {
			cwd,
			mode,
			cpu: config.cpu,
			memoryMb: config.memoryMb,
			gpu: config.gpu,
			sandboxTimeoutSec: config.sandboxTimeoutSec,
			idleTimeoutSec: config.idleTimeoutSec,
			maxArchiveMb: config.maxArchiveMb,
			syncDotEnv: config.syncDotEnv,
			allowHomeDirSync: config.allowHomeDirSync,
			image: config.image,
			ports: config.ports,
			volumes: config.volumes,
		};
	}

	async ensureConfigured(cwd: string, mode: ModalMode, config: ModalConfig): Promise<BridgeStatus> {
		const payload = this.buildConfigurePayload(cwd, mode, config);
		const signature = JSON.stringify(payload);

		if (this.isRunning() && this.configuredSignature === signature) {
			if (this.lastStatus) {
				return this.lastStatus;
			}
			return this.status();
		}

		while (this.configureInFlight) {
			if (this.configureInFlightSignature === signature) {
				return this.configureInFlight;
			}
			try {
				await this.configureInFlight;
			} catch {
				// Previous configure failed; proceed with our configure attempt.
			}
			if (this.isRunning() && this.configuredSignature === signature && this.lastStatus) {
				return this.lastStatus;
			}
		}

		let run!: Promise<BridgeStatus>;
		run = (async (): Promise<BridgeStatus> => {
			const status = await this.call<BridgeStatus>("configure", payload);
			if (this.configureInFlight === run && this.isRunning()) {
				this.configuredSignature = signature;
				this.lastStatus = status;
				this.emitStateFromStatus(status);
			}
			return status;
		})();

		this.configureInFlight = run;
		this.configureInFlightSignature = signature;
		try {
			return await run;
		} finally {
			if (this.configureInFlight === run) {
				this.configureInFlight = null;
				this.configureInFlightSignature = null;
			}
		}
	}

	async configure(cwd: string, mode: ModalMode, config: ModalConfig): Promise<BridgeStatus> {
		const payload = this.buildConfigurePayload(cwd, mode, config);
		const signature = JSON.stringify(payload);
		const status = await this.call<BridgeStatus>("configure", payload);
		this.configuredSignature = signature;
		this.lastStatus = status;
		this.emitStateFromStatus(status);
		return status;
	}

	async status(): Promise<BridgeStatus> {
		const status = await this.call<BridgeStatus>("status", {});
		this.lastStatus = status;
		this.emitStateFromStatus(status);
		return status;
	}

	async reconfigure(params: BridgeReconfigureParams): Promise<BridgeStatus> {
		const cleanParams: Record<string, unknown> = {};
		if (params.cpu !== undefined) cleanParams.cpu = params.cpu;
		if (params.memoryMb !== undefined) cleanParams.memoryMb = params.memoryMb;
		if (params.gpu !== undefined) cleanParams.gpu = params.gpu;
		if (params.ports !== undefined) cleanParams.ports = params.ports;
		if (params.volumes !== undefined) cleanParams.volumes = params.volumes;
		if (params.image !== undefined) cleanParams.image = params.image;

		const status = await this.call<BridgeStatus>("reconfigure", cleanParams);
		this.configuredSignature = null;
		this.lastStatus = status;
		this.emitStateFromStatus(status);
		return status;
	}

	async tunnelList(): Promise<BridgeTunnelListResult> {
		return this.call<BridgeTunnelListResult>("tunnel_list", {});
	}

	async execBash(
		params: BridgeExecBashParams,
		options?: { onOutput?: (chunk: Buffer) => void; signal?: AbortSignal },
	): Promise<BridgeExecBashResult> {
		const rpcParams: Record<string, unknown> = {
			command: params.command,
			cwd: params.cwd,
			...(params.timeoutSec !== undefined ? { timeoutSec: params.timeoutSec } : {}),
			...(params.env !== undefined ? { env: params.env } : {}),
			...(params.syncPush !== undefined ? { syncPush: params.syncPush } : {}),
			...(params.syncPull !== undefined ? { syncPull: params.syncPull } : {}),
		};
		return this.call<BridgeExecBashResult>("exec_bash", rpcParams, {
			onOutput: options?.onOutput,
			signal: options?.signal,
			cancelOnAbort: true,
			timeoutMs: undefined,
		});
	}

	async cancel(targetId: string): Promise<{ cancelled: boolean }> {
		return this.call<{ cancelled: boolean }>("cancel", { targetId }, { timeoutMs: 5_000 });
	}

	async syncPush(): Promise<BridgeSyncResult> {
		return this.call<BridgeSyncResult>("sync_push", {});
	}

	async review(save = false): Promise<{ changes: number; bundle?: string }> {
		return this.call("review", { save });
	}

	async syncPull(): Promise<BridgeSyncResult> {
		return this.call<BridgeSyncResult>("sync_pull", {});
	}

	async fsOp<T = Record<string, unknown>>(
		params: Record<string, unknown>,
		options?: BridgeFsOpOptions,
	): Promise<T> {
		return this.call<T>("fs_op", params, {
			signal: options?.signal,
			timeoutMs: options?.timeoutMs ?? DEFAULT_FS_OP_TIMEOUT_MS,
		});
	}

	async hibernate(): Promise<BridgeStatus> {
		const status = await this.call<BridgeStatus>("hibernate", {});
		this.lastStatus = status;
		this.emitStateFromStatus(status);
		return status;
	}

	async stop(pull = false): Promise<BridgeStatus> {
		const status = await this.call<BridgeStatus>("stop", { pull });
		this.configuredSignature = null;
		this.lastStatus = status;
		this.emitStateFromStatus(status);
		return status;
	}

	async stopAndClose(pull = false): Promise<void> {
		const proc = this.proc;
		if (!proc) return;

		if (this.isRunning()) {
			const stopTimeoutMs = pull ? STOP_PULL_RPC_TIMEOUT_MS : STOP_RPC_TIMEOUT_MS;
			let stopTimer: ReturnType<typeof setTimeout> | undefined;
			try {
				const stopCall = this.call("stop", { pull }, { timeoutMs: stopTimeoutMs });
				stopCall.catch(() => {});
				await Promise.race([
					stopCall,
					new Promise<void>((resolve) => {
						stopTimer = setTimeout(resolve, stopTimeoutMs);
						stopTimer.unref();
					}),
				]);
			} catch {
				// Best effort graceful stop before termination.
			} finally {
				if (stopTimer !== undefined) {
					clearTimeout(stopTimer);
				}
			}
		}

		if (this.proc === proc) {
			this.proc = null;
			this.configuredSignature = null;
			this.lastStatus = null;
			this.configureInFlight = null;
			this.configureInFlightSignature = null;
			this.failAllPending("Modal bridge stopped.");
			this.emitState({ event: "state", state: "cold", activity: null, tunnels: {} });
		}

		try {
			proc.stdin.end();
		} catch {
			// Ignore already closed stdin.
		}

		if (proc.exitCode === null && proc.signalCode === null) {
			await new Promise<void>((resolve) => {
				let killTimer: ReturnType<typeof setTimeout> | undefined;
				const finish = (): void => {
					if (killTimer !== undefined) {
						clearTimeout(killTimer);
						killTimer = undefined;
					}
					proc.off("exit", finish);
					proc.off("close", finish);
					resolve();
				};

				proc.once("exit", finish);
				proc.once("close", finish);

				try {
					proc.kill("SIGTERM");
				} catch {
					finish();
					return;
				}

				killTimer = setTimeout(() => {
					try {
						if (proc.exitCode === null && proc.signalCode === null) {
							proc.kill("SIGKILL");
						}
					} catch {
						// Ignore already exited child.
					}
					finish();
				}, SIGTERM_GRACE_MS);
				killTimer.unref();
			});
		}
	}

	private emitStateFromStatus(status: BridgeStatus): void {
		if (!status || typeof status !== "object") return;
		this.emitState({
			type: "event",
			event: "state",
			state: normalizeSandboxState(status.state),
			activity: status.activity ?? null,
			cpu: status.cpu,
			memoryMb: status.memoryMb,
			gpu: status.gpu,
			ports: Array.isArray(status.ports) ? status.ports : undefined,
			volumes: status.volumes,
			tunnels: status.tunnels,
			sandboxId: status.sandboxId,
			snapshotImageId: status.snapshotImageId,
		});
	}
}
