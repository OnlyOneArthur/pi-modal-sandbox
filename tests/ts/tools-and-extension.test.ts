import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, it } from "node:test";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { ModalBridgeClient } from "../../src/bridge-client.ts";
import { DEFAULT_MODAL_CONFIG } from "../../src/config.ts";
import modalBackendExtension from "../../src/index.ts";
import {
	createModalBashOperations,
	createModalLsOperations,
	HostToolToggleManager,
	registerModalTools,
} from "../../src/tools.ts";
import type {
	BridgeExecBashParams,
	BridgeExecBashResult,
	BridgeReconfigureParams,
	BridgeStateEvent,
	BridgeStatus,
	BridgeSyncResult,
	ModalConfig,
	ModalMode,
} from "../../src/types.ts";

interface RegisteredToolRecord {
	name: string;
	execute: (
		toolCallId: string,
		params: Record<string, unknown>,
		signal: AbortSignal | undefined,
		onUpdate: ((partial: unknown) => void) | undefined,
		ctx: ExtensionContext,
	) => Promise<{ content: Array<{ type: string; text?: string }>; details?: unknown }>;
}

interface RegisteredCommandRecord {
	description: string;
	getArgumentCompletions?: (prefix: string) => Array<{ value: string; label: string }> | null;
	handler: (args: string, ctx: ExtensionContext) => Promise<void>;
}

interface HarnessOptions {
	activeTools?: string[];
	flags?: Record<string, string | boolean>;
	entries?: Array<{ type: string; customType?: string; data?: unknown }>;
}

function createFakeBridge(overrides?: {
	running?: boolean;
	fsOpImpl?: (
		params: Record<string, unknown>,
		options?: { signal?: AbortSignal; timeoutMs?: number },
	) => Promise<unknown>;
	execBashImpl?: (
		params: BridgeExecBashParams,
		options?: { onOutput?: (chunk: Buffer) => void; signal?: AbortSignal },
	) => Promise<BridgeExecBashResult>;
	reconfigureImpl?: (patch: BridgeReconfigureParams) => Promise<BridgeStatus>;
	configureImpl?: (cwd: string, mode: ModalMode, config: ModalConfig) => Promise<BridgeStatus>;
	reviewError?: Error;
	syncPullImpl?: () => Promise<BridgeSyncResult>;
	stopAndCloseImpl?: (pull?: boolean) => Promise<void>;
}) {
	const listeners = new Set<(ev: BridgeStateEvent) => void>();
	const fsOpCalls: Array<{
		params: Record<string, unknown>;
		options?: { signal?: AbortSignal; timeoutMs?: number };
	}> = [];
	const execBashCalls: Array<{
		params: BridgeExecBashParams;
		options?: { onOutput?: (chunk: Buffer) => void; signal?: AbortSignal };
	}> = [];
	const reconfigureCalls: BridgeReconfigureParams[] = [];
	const configureCalls: Array<{ cwd: string; mode: ModalMode; config: ModalConfig }> = [];
	const stopAndCloseCalls: boolean[] = [];
	let syncPullCalls = 0;
	let running = overrides?.running ?? false;

	const baseStatus = (): BridgeStatus => ({
		state: running ? "running" : "cold",
		mode: "full",
		cwd: "/tmp",
		unsafeRoot: false,
		sandboxId: running ? "sb-test-1" : null,
		snapshotImageId: null,
		cpu: 4,
		memoryMb: 8192,
		gpu: null,
		activeOps: 0,
		idleTimeoutSec: 600,
		ports: [],
		volumes: {},
		tunnels: {},
		activity: null,
	});

	const bridge = {
		setRunning(val: boolean): void {
			running = val;
		},
		emitState(ev: BridgeStateEvent): void {
			for (const listener of listeners) {
				listener(ev);
			}
		},
		getListenerCount(): number {
			return listeners.size;
		},
		isRunning(): boolean {
			return running;
		},
		onStateEvent(listener: (ev: BridgeStateEvent) => void): () => void {
			listeners.add(listener);
			return () => {
				listeners.delete(listener);
			};
		},
		async ensureConfigured(cwd: string, mode: ModalMode, config: ModalConfig): Promise<BridgeStatus> {
			configureCalls.push({ cwd, mode, config });
			if (overrides?.configureImpl) {
				return overrides.configureImpl(cwd, mode, config);
			}
			running = true;
			return baseStatus();
		},
		async configure(cwd: string, mode: ModalMode, config: ModalConfig): Promise<BridgeStatus> {
			configureCalls.push({ cwd, mode, config });
			if (overrides?.configureImpl) {
				return overrides.configureImpl(cwd, mode, config);
			}
			return baseStatus();
		},
		async status(): Promise<BridgeStatus> {
			return baseStatus();
		},
		async reconfigure(patch: BridgeReconfigureParams): Promise<BridgeStatus> {
			reconfigureCalls.push(patch);
			if (overrides?.reconfigureImpl) {
				return overrides.reconfigureImpl(patch);
			}
			return baseStatus();
		},
		async execBash(
			params: BridgeExecBashParams,
			options?: { onOutput?: (chunk: Buffer) => void; signal?: AbortSignal },
		): Promise<BridgeExecBashResult> {
			execBashCalls.push({ params, options });
			if (overrides?.execBashImpl) {
				return overrides.execBashImpl(params, options);
			}
			return { exitCode: 0 };
		},
		async fsOp<T = Record<string, unknown>>(
			params: Record<string, unknown>,
			options?: { signal?: AbortSignal; timeoutMs?: number },
		): Promise<T> {
			fsOpCalls.push({ params, options });
			if (overrides?.fsOpImpl) {
				return (await overrides.fsOpImpl(params, options)) as T;
			}
			return {} as T;
		},
		async review(save = false) {
			if (save && overrides?.reviewError) throw overrides.reviewError;
			return { changes: 1, bundle: save ? "review-id" : undefined };
		},
		async syncPull(): Promise<BridgeSyncResult> {
			syncPullCalls++;
			if (overrides?.syncPullImpl) {
				return overrides.syncPullImpl();
			}
			return { pulled: 2, deleted: 0 };
		},
		async syncPush(): Promise<BridgeSyncResult> {
			return { pushed: 1 };
		},
		async stopAndClose(pull = false): Promise<void> {
			stopAndCloseCalls.push(pull);
			if (overrides?.stopAndCloseImpl) {
				await overrides.stopAndCloseImpl(pull);
			}
			running = false;
		},
		async stop(): Promise<BridgeStatus> {
			running = false;
			return baseStatus();
		},
		async hibernate(): Promise<BridgeStatus> {
			return { ...baseStatus(), state: "hibernated" };
		},
		async tunnelList() {
			return { ports: [], tunnels: {} };
		},
	};

	return {
		bridge: bridge as unknown as ModalBridgeClient,
		controls: bridge,
		fsOpCalls,
		execBashCalls,
		reconfigureCalls,
		configureCalls,
		stopAndCloseCalls,
		getSyncPullCalls: () => syncPullCalls,
	};
}

function createFakePi(opts: HarnessOptions = {}) {
	const handlers = new Map<string, Array<(event: unknown, ctx: ExtensionContext) => unknown>>();
	const tools = new Map<string, RegisteredToolRecord>();
	const commands = new Map<string, RegisteredCommandRecord>();
	const flags = new Map<string, string | boolean>(Object.entries(opts.flags ?? {}));
	const sentMessages: Array<{ customType: string; content: unknown; display: boolean }> = [];
	const appendedEntries: Array<{ type: "custom"; customType: string; data?: unknown }> = [];
	const sessionEntries: Array<{ type: string; customType?: string; data?: unknown }> = [
		...(opts.entries ?? []),
	];
	let activeTools = [...(opts.activeTools ?? ["bash", "read", "write", "edit", "ls", "find", "grep"])];

	const pi = {
		registerFlag(_name: string, _config: unknown): void {},
		getFlag(name: string): string | boolean | undefined {
			return flags.get(name);
		},
		registerTool(def: RegisteredToolRecord): void {
			tools.set(def.name, def);
		},
		registerCommand(name: string, def: RegisteredCommandRecord): void {
			commands.set(name, def);
		},
		on(event: string, handler: (event: unknown, ctx: ExtensionContext) => unknown): void {
			const list = handlers.get(event) ?? [];
			list.push(handler);
			handlers.set(event, list);
		},
		sendMessage(msg: { customType: string; content: unknown; display: boolean }): void {
			sentMessages.push(msg);
		},
		appendEntry(customType: string, data?: unknown): void {
			const entry = { type: "custom" as const, customType, data };
			appendedEntries.push(entry);
			sessionEntries.push(entry);
		},
		getActiveTools(): string[] {
			return [...activeTools];
		},
		setActiveTools(next: string[]): void {
			activeTools = [...next];
		},
	};

	const emitEvent = async (name: string, event: unknown, ctx: ExtensionContext): Promise<unknown> => {
		const list = handlers.get(name) ?? [];
		let lastResult: unknown;
		for (const fn of list) {
			lastResult = await fn(event, ctx);
		}
		return lastResult;
	};

	return {
		pi: pi as unknown as ExtensionAPI,
		tools,
		commands,
		sentMessages,
		appendedEntries,
		sessionEntries,
		emitEvent,
		setFlag(name: string, value: string | boolean): void {
			flags.set(name, value);
		},
		getActiveTools: () => [...activeTools],
	};
}

function createMockCtx(options: {
	cwd: string;
	hasUI: boolean;
	sessionEntries?: Array<{ type: string; customType?: string; data?: unknown }>;
	confirmImpl?: (title: string, body: string) => Promise<boolean>;
}) {
	const notifications: Array<{ message: string; level: string }> = [];
	const statuses: Array<string | undefined> = [];
	const widgets: Array<unknown> = [];

	const ctx = {
		cwd: options.cwd,
		hasUI: options.hasUI,
		mode: options.hasUI ? "tui" : "print",
		sessionManager: {
			getEntries: () => options.sessionEntries ?? [],
			getSessionId: () => "sess-mock-1",
			getSessionFile: () => undefined,
		},
		ui: {
			notify: (message: string, level = "info") => {
				notifications.push({ message, level });
			},
			setStatus: (_key: string, text: string | undefined) => {
				statuses.push(text);
			},
			setWidget: (_key: string, content: unknown) => {
				widgets.push(content);
			},
			confirm: async (title: string, body: string) => {
				if (options.confirmImpl) {
					return options.confirmImpl(title, body);
				}
				return false;
			},
		},
	};

	return {
		ctx: ctx as unknown as ExtensionContext,
		notifications,
		statuses,
		widgets,
	};
}

function makeTempEnv(): { tmpDir: string; agentDir: string; projectDir: string; env: NodeJS.ProcessEnv } {
	const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-ext-test-"));
	const agentDir = path.join(tmpDir, "agent");
	const projectDir = path.join(tmpDir, "project");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(projectDir, { recursive: true });
	return {
		tmpDir,
		agentDir,
		projectDir,
		env: { ...process.env, PI_CODING_AGENT_DIR: agentDir },
	};
}

describe("modal tools (src/tools.ts)", () => {
	it("executes full-mode ls in a single fs_op(ls) RPC for 50 entries with / dir suffix and case-insensitive sort", async () => {
		const entries: string[] = [];
		const entryTypes: Record<string, "dir" | "file" | "symlink"> = {};
		for (let i = 0; i < 50; i++) {
			const prefix = i % 2 === 0 ? "Dir" : "file";
			const name = `${prefix}_${String(49 - i).padStart(2, "0")}`;
			entries.push(name);
			entryTypes[name] = i % 2 === 0 ? "dir" : "file";
		}

		const fake = createFakeBridge({
			fsOpImpl: async (params) => {
				assert.equal(params.op, "ls");
				assert.equal(params.path, "/workspace/src");
				return {
					exists: true,
					isDirectory: true,
					entries,
					entryTypes,
				};
			},
		});

		const piHarness = createFakePi();
		registerModalTools(piHarness.pi, {
			getMode: () => "full",
			getConfig: () => DEFAULT_MODAL_CONFIG,
			getCwd: () => "/tmp/project",
			getBridge: () => fake.bridge,
			ensureBridgeReady: async () => {},
		});

		const lsTool = piHarness.tools.get("ls");
		assert.ok(lsTool);

		const ac = new AbortController();
		const { ctx } = createMockCtx({ cwd: "/tmp/project", hasUI: false });
		const res = await lsTool.execute("tc-1", { path: "src" }, ac.signal, undefined, ctx);

		assert.equal(fake.fsOpCalls.length, 1, "expected exactly 1 fs_op(ls) RPC for 50 entries");
		assert.equal(fake.fsOpCalls[0]?.params.op, "ls");
		assert.equal(fake.fsOpCalls[0]?.options?.signal, ac.signal);

		const text = res.content[0]?.text ?? "";
		const lines = text.split("\n");
		assert.equal(lines.length, 50);

		const expectedSorted = [...entries]
			.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
			.map((name) => (entryTypes[name] === "dir" ? `${name}/` : name));
		assert.deepEqual(lines, expectedSorted);
	});

	it("createModalLsOperations.stat calls op='stat' and forwards signal", async () => {
		const fake = createFakeBridge({
			fsOpImpl: async (params) => {
				if (params.op === "stat") {
					return { exists: true, isDirectory: true };
				}
				return { exists: false };
			},
		});

		const ac = new AbortController();
		const ops = createModalLsOperations(fake.bridge, "/tmp/project", ac.signal);
		const st = await ops.stat("/tmp/project/subdir");
		assert.equal(st.isDirectory(), true);
		assert.equal(fake.fsOpCalls.length, 1);
		assert.equal(fake.fsOpCalls[0]?.params.op, "stat");
		assert.equal(fake.fsOpCalls[0]?.params.path, "/workspace/subdir");
		assert.equal(fake.fsOpCalls[0]?.options?.signal, ac.signal);
	});

	it("createModalBashOperations throws 'aborted' on cancel, 'timeout:<sec>' on timedOut, and allowlists PI_* env vars", async () => {
		const fakeCancel = createFakeBridge({
			execBashImpl: async () => ({ exitCode: 130, cancelled: true }),
		});
		const cancelOps = createModalBashOperations({
			bridge: fakeCancel.bridge,
			localCwd: "/tmp/project",
			mode: "full",
		});

		await assert.rejects(
			() =>
				cancelOps.exec("sleep 10", "/tmp/project", {
					onData: () => {},
					env: {
						PI_SESSION_ID: "sess-1",
						PI_PROVIDER: "anthropic",
						PI_MODEL: "claude-sonnet",
						PI_REASONING_LEVEL: "high",
						PI_SESSION_FILE: "/tmp/secret/session.jsonl",
						PI_API_KEY: "secret-key",
						AWS_SECRET_ACCESS_KEY: "aws-secret",
					},
				}),
			/^Error: aborted$/,
		);

		assert.deepEqual(fakeCancel.execBashCalls[0]?.params.env, {
			PI_SESSION_ID: "sess-1",
			PI_PROVIDER: "anthropic",
			PI_MODEL: "claude-sonnet",
			PI_REASONING_LEVEL: "high",
		});

		const fakeTimeout = createFakeBridge({
			execBashImpl: async () => ({ exitCode: 124, timedOut: true }),
		});
		const timeoutOps = createModalBashOperations({
			bridge: fakeTimeout.bridge,
			localCwd: "/tmp/project",
			mode: "full",
		});

		await assert.rejects(
			() =>
				timeoutOps.exec("sleep 99", "/tmp/project", {
					onData: () => {},
					timeout: 45,
				}),
			/^Error: timeout:45$/,
		);

		const preAborted = new AbortController();
		preAborted.abort();
		await assert.rejects(
			() =>
				timeoutOps.exec("echo hi", "/tmp/project", {
					onData: () => {},
					signal: preAborted.signal,
				}),
			/^Error: aborted$/,
		);
	});

	it("blocks LLM @local directive by default in bash tool and forwards signal on remote read/grep", async () => {
		const fake = createFakeBridge({
			fsOpImpl: async (params) => {
				if (params.op === "access") return { ok: true };
				if (params.op === "detect_mime") return { mimeType: null };
				if (params.op === "read") {
					return { contentB64: Buffer.from("line1\nline2\nline3", "utf-8").toString("base64") };
				}
				if (params.op === "grep") {
					return { lines: ["src/a.ts:1:hello"], matchLimitReached: false, linesTruncated: false };
				}
				return {};
			},
		});

		const piHarness = createFakePi();
		registerModalTools(piHarness.pi, {
			getMode: () => "full",
			getConfig: () => DEFAULT_MODAL_CONFIG,
			getCwd: () => "/tmp/project",
			getBridge: () => fake.bridge,
			ensureBridgeReady: async () => {},
		});

		const { ctx } = createMockCtx({ cwd: "/tmp/project", hasUI: false });
		const bashTool = piHarness.tools.get("bash")!;
		await bashTool.execute("tc-b1", { command: "@local echo hi" }, undefined, undefined, ctx);
		assert.equal(fake.execBashCalls.length, 1, "LLM @local must route to Modal when disabled");

		const ac = new AbortController();
		const readTool = piHarness.tools.get("read")!;
		const readRes = await readTool.execute(
			"tc-r1",
			{ path: "foo.txt", offset: 2, limit: 1 },
			ac.signal,
			undefined,
			ctx,
		);
		assert.ok((readRes.content[0]?.text ?? "").includes("line2"));
		assert.ok((readRes.content[0]?.text ?? "").includes("1 more lines in file"));
		assert.ok(fake.fsOpCalls.every((c) => c.options?.signal === ac.signal));

		const grepTool = piHarness.tools.get("grep")!;
		await grepTool.execute("tc-g1", { pattern: "hello" }, ac.signal, undefined, ctx);
		const grepCall = fake.fsOpCalls.find((c) => c.params.op === "grep");
		assert.ok(grepCall);
		assert.equal(grepCall.options?.signal, ac.signal);
	});

	it("HostToolToggleManager supports custom configurable hostOnlyTools", () => {
		const piHarness = createFakePi({ activeTools: ["bash", "read", "custom_host_scanner", "ffgrep"] });
		const mgr = new HostToolToggleManager(["custom_host_scanner"]);
		const hidden = mgr.hideForFullMode(piHarness.pi);
		assert.deepEqual(hidden, ["custom_host_scanner"]);
		assert.deepEqual(piHarness.getActiveTools(), ["bash", "read", "ffgrep"]);
		mgr.restore(piHarness.pi);
		assert.ok(piHarness.getActiveTools().includes("custom_host_scanner"));
	});
});

describe("modal backend extension (src/index.ts)", () => {
	it("non-UI /modal off fails closed in active full mode, /modal off discard succeeds, and non-UI /modal status emits via pi.sendMessage", async () => {
		const { tmpDir, projectDir, env } = makeTempEnv();
		try {
			const fake = createFakeBridge({ running: true, reviewError: new Error("disk full") });
			const piHarness = createFakePi();
			modalBackendExtension(piHarness.pi, { bridge: fake.bridge, env });

			const { ctx } = createMockCtx({ cwd: projectDir, hasUI: false });
			await piHarness.emitEvent("session_start", { type: "session_start", reason: "startup" }, ctx);

			const modalCmd = piHarness.commands.get("modal")!;
			await modalCmd.handler("full", ctx);
			fake.controls.emitState({ event: "state", state: "running", cpu: 4, memoryMb: 8192 });

			piHarness.sentMessages.length = 0;
			await modalCmd.handler("off", ctx);

			assert.equal(fake.stopAndCloseCalls.length, 0, "must NOT stop sandbox without confirmation");
			assert.equal(piHarness.sentMessages.length, 1);
			assert.equal(piHarness.sentMessages[0]?.customType, "pi-modal");
			assert.equal(
				piHarness.sentMessages[0]?.content,
				"Sandbox kept running: Error: disk full",
			);

			// Non-UI /modal status emits via pi.sendMessage and still reports mode=full
			piHarness.sentMessages.length = 0;
			await modalCmd.handler("status", ctx);
			assert.equal(piHarness.sentMessages.length, 1);
			assert.equal(piHarness.sentMessages[0]?.customType, "pi-modal");
			assert.ok(String(piHarness.sentMessages[0]?.content).includes("mode=full"));

			// Explicit /modal off discard succeeds in non-UI mode
			piHarness.sentMessages.length = 0;
			await modalCmd.handler("off discard", ctx);
			assert.deepEqual(fake.stopAndCloseCalls, [false]);
			assert.ok(
				piHarness.sentMessages.some((m) =>
					String(m.content).includes("Modal backend disabled (mode=off)."),
				),
			);
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	it("rolls back sessionOverrides cleanly when /modal scale, /modal gpu, or /modal volume add fail reconfigure", async () => {
		const { tmpDir, projectDir, env } = makeTempEnv();
		try {
			const fake = createFakeBridge({
				running: true,
				reconfigureImpl: async () => {
					throw new Error("quota exceeded");
				},
			});
			const piHarness = createFakePi();
			modalBackendExtension(piHarness.pi, { bridge: fake.bridge, env });

			const { ctx, notifications } = createMockCtx({ cwd: projectDir, hasUI: true, confirmImpl: async () => true });
			await piHarness.emitEvent("session_start", { type: "session_start", reason: "startup" }, ctx);

			const modalCmd = piHarness.commands.get("modal")!;
			await modalCmd.handler("bash", ctx);
			const entriesBefore = piHarness.appendedEntries.length;

			// Invalid bounds rejected upfront before hitting bridge.reconfigure
			await modalCmd.handler("scale 999", ctx);
			await modalCmd.handler("gpu BOGUSGPU", ctx);
			await modalCmd.handler("volume add ../bad:/cache", ctx);
			assert.equal(fake.reconfigureCalls.length, 0);

			// Failed scale rolls back to 4c/8G
			notifications.length = 0;
			await modalCmd.handler("scale 8 16384", ctx);
			assert.ok(notifications.some((n) => n.level === "error" && n.message.includes("Scale failed")));

			notifications.length = 0;
			await modalCmd.handler("status", ctx);
			assert.ok(
				notifications.some((n) => n.message.includes("Compute: 4c/8G")),
				`expected rolled-back compute 4c/8G, got: ${notifications.map((n) => n.message).join(" | ")}`,
			);

			// Failed gpu rolls back to off
			notifications.length = 0;
			await modalCmd.handler("gpu H100", ctx);
			assert.ok(
				notifications.some((n) => n.level === "error" && n.message.includes("GPU update failed")),
			);

			notifications.length = 0;
			await modalCmd.handler("gpu", ctx);
			assert.ok(notifications.some((n) => n.message.includes("Current GPU: off")));

			// Failed volume add rolls back volumes to empty
			notifications.length = 0;
			await modalCmd.handler("volume add pip-cache:/cache/pip/", ctx);
			assert.ok(
				notifications.some((n) => n.level === "error" && n.message.includes("Volume add failed")),
			);

			notifications.length = 0;
			await modalCmd.handler("volume list", ctx);
			assert.ok(notifications.some((n) => n.message.includes("No persistent volumes configured")));

			// No failed mutation was persisted to session state
			assert.equal(piHarness.appendedEntries.length, entriesBefore);
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	it("before_agent_start returns cache-stable systemPrompt across tunnel/scale/gpu/volume updates and omits @local by default", async () => {
		const { tmpDir, agentDir, projectDir, env } = makeTempEnv();
		try {
			const fake = createFakeBridge({ running: false });
			const piHarness = createFakePi();
			modalBackendExtension(piHarness.pi, { bridge: fake.bridge, env });

			const { ctx } = createMockCtx({ cwd: projectDir, hasUI: false });
			await piHarness.emitEvent("session_start", { type: "session_start", reason: "startup" }, ctx);

			const modalCmd = piHarness.commands.get("modal")!;
			await modalCmd.handler("full", ctx);

			const before = (await piHarness.emitEvent(
				"before_agent_start",
				{ type: "before_agent_start", systemPrompt: "BASE_PROMPT" },
				ctx,
			)) as { systemPrompt: string };

			assert.ok(before.systemPrompt.startsWith("BASE_PROMPT"));
			assert.equal(before.systemPrompt.includes("@local"), false, "must omit @local by default");

			// Mutate compute, GPU, volumes, and live tunnels
			await modalCmd.handler("scale 16 32768", ctx);
			await modalCmd.handler("gpu A100", ctx);
			await modalCmd.handler("volume add data:/data", ctx);
			fake.controls.emitState({
				event: "state",
				state: "running",
				cpu: 16,
				memoryMb: 32768,
				gpu: "A100",
				tunnels: { "3000": "https://abc123.modal.run" },
			});

			const after = (await piHarness.emitEvent(
				"before_agent_start",
				{ type: "before_agent_start", systemPrompt: "BASE_PROMPT" },
				ctx,
			)) as { systemPrompt: string };

			assert.equal(after.systemPrompt, before.systemPrompt, "systemPrompt must be cache-stable");

			// Also verify bash mode omits @local by default, and includes it when allowLlmLocalDirective=true
			await modalCmd.handler("bash", ctx);
			const bashDefault = (await piHarness.emitEvent(
				"before_agent_start",
				{ type: "before_agent_start", systemPrompt: "BASE_PROMPT" },
				ctx,
			)) as { systemPrompt: string };
			assert.equal(bashDefault.systemPrompt.includes("@local"), false);

			fs.writeFileSync(
				path.join(agentDir, "modal-backend.json"),
				JSON.stringify({ allowLlmLocalDirective: true }),
			);
			await piHarness.emitEvent("session_start", { type: "session_start", reason: "startup" }, ctx);
			await modalCmd.handler("bash", ctx);
			const bashAllowed = (await piHarness.emitEvent(
				"before_agent_start",
				{ type: "before_agent_start", systemPrompt: "BASE_PROMPT" },
				ctx,
			)) as { systemPrompt: string };
			assert.ok(bashAllowed.systemPrompt.includes("@local "));
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	it("getArgumentCompletions includes trust and does not re-suggest after trailing space on completed 2-token command", () => {
		const { tmpDir, env } = makeTempEnv();
		try {
			const fake = createFakeBridge();
			const piHarness = createFakePi();
			modalBackendExtension(piHarness.pi, { bridge: fake.bridge, env });

			const complete = piHarness.commands.get("modal")!.getArgumentCompletions!;
			assert.ok(complete("tr")?.some((c) => c.value === "trust"));
			assert.ok(complete("off ")?.some((c) => c.value === "off pull"));
			assert.ok(complete("off p")?.some((c) => c.value === "off pull"));
			assert.equal(complete("off pull "), null);
			assert.equal(complete("widget on "), null);
			assert.equal(complete("gpu H100 "), null);
			assert.equal(complete("tunnel add "), null);
			assert.equal(complete("volume list "), null);
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	it("handles /modal trust, reload/resume state restore, reload pull-on-shutdown, listener unsubscribe, and width-aware widget", async () => {
		const { tmpDir, projectDir, env } = makeTempEnv();
		try {
			fs.mkdirSync(path.join(projectDir, ".pi"), { recursive: true });
			fs.writeFileSync(
				path.join(projectDir, ".pi", "modal.json"),
				JSON.stringify({ cpu: 8, ports: [3000] }),
			);

			const fake = createFakeBridge({ running: true });
			const piHarness = createFakePi({ flags: { modal: "bash" } });
			modalBackendExtension(piHarness.pi, { bridge: fake.bridge, env });

			const ui = createMockCtx({
				cwd: projectDir,
				hasUI: true,
				sessionEntries: piHarness.sessionEntries,
			});
			await piHarness.emitEvent("session_start", { type: "session_start", reason: "startup" }, ui.ctx);

			// Untrusted warning emitted on startup; cpu remains default 4
			assert.ok(ui.notifications.some((n) => n.message.includes("/modal trust")));

			// Widget factory is width-aware and truncates long lines safely
			fake.controls.emitState({
				event: "state",
				state: "running",
				tunnels: { "3000": "https://very-long-tunnel-subdomain-name.modal.run/path" },
			});
			const lastWidget = ui.widgets[ui.widgets.length - 1];
			assert.equal(typeof lastWidget, "function", "expected widget component factory");
			const component = (lastWidget as (t: unknown, th: unknown) => { render(w: number): string[] })(
				null,
				null,
			);
			const narrowLines = component.render(30);
			assert.equal(narrowLines.length, 2);
			assert.ok(narrowLines.every((line) => line.length <= 30));

			// /modal trust enables .pi/modal.json and syncs running bridge
			const modalCmd = piHarness.commands.get("modal")!;
			await modalCmd.handler("trust", ui.ctx);
			assert.ok(fake.configureCalls.some((c) => c.config.cpu === 8 && c.config.ports.includes(3000)));

			// Switch to full mode and trigger reload shutdown -> stopAndClose(true) + unsubscribe
			await modalCmd.handler("full", ui.ctx);
			fake.controls.emitState({ event: "state", state: "running" });
			assert.equal(fake.controls.getListenerCount(), 1);

			await piHarness.emitEvent(
				"session_shutdown",
				{ type: "session_shutdown", reason: "reload" },
				ui.ctx,
			);
			assert.deepEqual(fake.stopAndCloseCalls, [true]);
			assert.equal(fake.controls.getListenerCount(), 0, "must unsubscribe state listener on shutdown");

			// Fresh extension instance on reload restores mode=full & projectTrusted=true from pi-modal-state
			const fake2 = createFakeBridge({ running: false });
			const piHarness2 = createFakePi({
				flags: { modal: "bash" },
				entries: piHarness.sessionEntries,
			});
			modalBackendExtension(piHarness2.pi, { bridge: fake2.bridge, env });
			const ui2 = createMockCtx({
				cwd: projectDir,
				hasUI: true,
				sessionEntries: piHarness2.sessionEntries,
			});
			await piHarness2.emitEvent("session_start", { type: "session_start", reason: "reload" }, ui2.ctx);

			ui2.notifications.length = 0;
			await piHarness2.commands.get("modal")!.handler("status", ui2.ctx);
			const statusText = ui2.notifications.map((n) => n.message).join("\n");
			assert.ok(statusText.includes("mode=full"), `expected restored mode=full, got: ${statusText}`);
			assert.ok(statusText.includes("Compute: 8c/8G"), `expected trusted project cpu=8, got: ${statusText}`);
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	it("ModalBridgeClient.ensureConfigured coalesces multiple waiting callers for a new signature without duplicate configure RPCs", async () => {
		const client = new ModalBridgeClient();
		let running = true;
		let configureCalls = 0;
		let resolveFirst!: (status: BridgeStatus) => void;
		let resolveSecond!: (status: BridgeStatus) => void;

		const mkStatus = (cpu: number): BridgeStatus => ({
			state: "running",
			mode: "bash",
			cwd: "/tmp/proj",
			unsafeRoot: false,
			sandboxId: "sb-1",
			snapshotImageId: null,
			cpu,
			memoryMb: 8192,
			gpu: null,
			activeOps: 0,
			idleTimeoutSec: 600,
			ports: [],
			volumes: {},
			tunnels: {},
			activity: null,
		});

		const clientAny = client as unknown as {
			isRunning: () => boolean;
			call: (method: string, params: Record<string, unknown>) => Promise<BridgeStatus>;
		};
		clientAny.isRunning = () => running;
		clientAny.call = async (method: string, params: Record<string, unknown>) => {
			assert.equal(method, "configure");
			configureCalls++;
			const callNum = configureCalls;
			return new Promise<BridgeStatus>((resolve) => {
				if (callNum === 1) resolveFirst = resolve;
				else resolveSecond = resolve;
				void params;
			});
		};

		const cfgA: ModalConfig = { ...DEFAULT_MODAL_CONFIG, cpu: 4 };
		const cfgB: ModalConfig = { ...DEFAULT_MODAL_CONFIG, cpu: 8 };

		const pA = client.ensureConfigured("/tmp/proj", "bash", cfgA);
		const pB1 = client.ensureConfigured("/tmp/proj", "bash", cfgB);
		const pB2 = client.ensureConfigured("/tmp/proj", "bash", cfgB);

		assert.equal(configureCalls, 1);
		resolveFirst(mkStatus(4));
		await pA;

		// Give queued microtasks a tick to kick off the single coalesced sigB configure
		await new Promise((r) => setTimeout(r, 10));
		assert.equal(configureCalls, 2, "two waiting sigB callers must coalesce into one configure RPC");
		resolveSecond(mkStatus(8));

		const [resB1, resB2] = await Promise.all([pB1, pB2]);
		assert.equal(resB1.cpu, 8);
		assert.equal(resB2.cpu, 8);
		running = false;
	});
});
