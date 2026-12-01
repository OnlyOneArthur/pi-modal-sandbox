import * as path from "node:path";
import {
	createLocalBashOperations,
	type ExtensionAPI,
	type ExtensionContext,
} from "@earendil-works/pi-coding-agent";
import { ModalBridgeClient } from "./bridge-client.ts";
import {
	CONFIG_BOUNDS,
	isValidGpuSpec,
	isValidMountPath,
	isValidVolumeName,
	loadModalConfig,
	normalizeGpu,
	normalizeMode,
	normalizeMountPath,
	resolvePackageRoot,
} from "./config.ts";
import { runModalDoctor } from "./doctor.ts";
import { resolveBashRouting } from "./routing.ts";
import { registerModalSubagentIfSafe } from "./subagent.ts";
import {
	computeRatePerSec,
	MODAL_GPU_RATES_PER_SEC,
	formatComputeSpec,
	formatCostUsd,
	formatDuration,
	hasUnknownGpuRate,
	ModalTelemetry,
} from "./telemetry.ts";
import {
	createModalBashOperations,
	HostToolToggleManager,
	registerModalTools,
} from "./tools.ts";
import {
	GUEST_WORKSPACE,
	type LoadedModalConfig,
	type ModalConfigOverrides,
	type ModalMode,
	type SubagentRegistrationResult,
} from "./types.ts";

const STATUS_KEY = "modal-backend";
const WIDGET_KEY = "pi-modal";
const STATE_ENTRY_TYPE = "pi-modal-state";

const MODAL_SUBCOMMANDS: ReadonlyArray<{ value: string; description: string }> = [
	{ value: "off", description: "Disable Modal backend (off [pull|discard])" },
	{ value: "bash", description: "Route shell commands to Modal with delta sync" },
	{ value: "full", description: "Route bash + file tools to Modal /workspace" },
	{ value: "status", description: "Show sandbox status, uptime, cost, tunnels & volumes" },
	{ value: "widget", description: "Toggle TUI status widget (widget [on|off])" },
	{ value: "doctor", description: "Run SDK, auth, provider, config & subagent checks" },
	{ value: "review", description: "List, diff, or apply local workspace reviews" },
	{ value: "rules", description: "Show local vs Modal bash routing rules" },
	{ value: "trust", description: "Trust current project's .pi/modal.json for this session" },
	{ value: "scale", description: "Resize compute (scale <cpu> [memoryMb])" },
	{ value: "gpu", description: "Attach or detach GPU (gpu <type|off>)" },
	{ value: "tunnel", description: "Manage HTTPS port tunnels (tunnel [list|add|rm])" },
	{ value: "volume", description: "Manage persistent volumes (volume [list|add|rm])" },
	{ value: "push", description: "Push local workspace delta to Modal" },
	{ value: "pull", description: "Pull Modal /workspace delta back to local disk" },
	{ value: "hibernate", description: "Snapshot filesystem and terminate container" },
	{ value: "stop", description: "Terminate Modal sandbox immediately" },
];

const GPU_COMPLETIONS = [
	"off",
	"T4",
	"L4",
	"A10G",
	"L40S",
	"A100",
	"A100-40GB",
	"A100-80GB",
	"H100",
	"H200",
	"B200",
];

type WidgetFactory = (
	tui: unknown,
	theme: unknown,
) => { render(width: number): string[]; invalidate(): void };

interface PersistedModalState {
	mode?: ModalMode;
	sessionOverrides: ModalConfigOverrides;
	projectTrusted: boolean;
	cwd?: string;
}

export interface ModalBackendExtensionOptions {
	bridge?: ModalBridgeClient;
	env?: NodeJS.ProcessEnv;
}

function safeSetStatus(ctx: ExtensionContext | null, text: string | undefined): void {
	if (!ctx?.hasUI) return;
	try {
		ctx.ui.setStatus(STATUS_KEY, text);
	} catch {
		// Stale or torn-down UI context during reload/shutdown.
	}
}

function safeSetWidget(ctx: ExtensionContext | null, factory: WidgetFactory | undefined): void {
	if (!ctx?.hasUI) return;
	try {
		ctx.ui.setWidget(WIDGET_KEY, factory);
	} catch {
		// Stale or torn-down UI context during reload/shutdown.
	}
}

function safeNotify(
	ctx: ExtensionContext | null,
	message: string,
	level: "info" | "warning" | "error" = "info",
): void {
	if (!ctx?.hasUI) return;
	try {
		ctx.ui.notify(message, level);
	} catch {
		// Stale or torn-down UI context during reload/shutdown.
	}
}

function buildUsageHelp(): string {
	return [
		"Usage: /modal <command>",
		"  off [pull|discard] | bash | full",
		"  status | widget [on|off] | doctor | rules | trust",
		"  scale <cpu> [memoryMb] | gpu <type|off>",
		"  tunnel [list|add <port>|rm <port>]",
		"  volume [list|add <name>:<mountPath>|rm <mountPath>]",
		"  push | pull | hibernate | stop",
	].join("\n");
}

function formatBridgeSyncMessage(action: "Push" | "Pull", res: Record<string, unknown>): string {
	const parts: string[] = [];
	if (typeof res.pushed === "number") parts.push(`${res.pushed} pushed`);
	if (typeof res.pulled === "number") parts.push(`${res.pulled} updated`);
	if (typeof res.deleted === "number") parts.push(`${res.deleted} deleted`);
	if (typeof res.changes === "number" && parts.length === 0) parts.push(`${res.changes} changes`);
	const warnings: string[] = [];
	const pushWarning = (raw: unknown): void => {
		if (typeof raw !== "string") return;
		const trimmed = raw.trim();
		if (trimmed && !warnings.includes(trimmed)) {
			warnings.push(trimmed);
		}
	};
	if (Array.isArray(res.warnings)) {
		for (const item of res.warnings) {
			pushWarning(item);
		}
	}
	pushWarning(res.warning);
	const summary = parts.length > 0 ? parts.join(", ") : "complete";
	const warnSuffix = warnings.length > 0 ? ` (${warnings.join("; ")})` : "";
	return `Modal ${action}: ${summary}${warnSuffix}`;
}

function readLatestPersistedState(ctx: ExtensionContext | null): PersistedModalState | null {
	let entries: unknown;
	try {
		entries = ctx?.sessionManager?.getEntries?.();
	} catch {
		return null;
	}
	if (!Array.isArray(entries)) return null;

	for (let i = entries.length - 1; i >= 0; i--) {
		const entry = entries[i] as {
			type?: unknown;
			customType?: unknown;
			data?: unknown;
		} | null;
		if (
			entry &&
			entry.type === "custom" &&
			entry.customType === STATE_ENTRY_TYPE &&
			entry.data &&
			typeof entry.data === "object" &&
			!Array.isArray(entry.data)
		) {
			const raw = entry.data as Record<string, unknown>;
			const savedMode =
				typeof raw.mode === "string" &&
				(raw.mode === "off" || raw.mode === "bash" || raw.mode === "full")
					? raw.mode
					: undefined;
			const savedOverrides =
				raw.sessionOverrides &&
				typeof raw.sessionOverrides === "object" &&
				!Array.isArray(raw.sessionOverrides)
					? structuredClone(raw.sessionOverrides as ModalConfigOverrides)
					: {};
			return {
				mode: savedMode,
				sessionOverrides: savedOverrides,
				projectTrusted: raw.projectTrusted === true,
				cwd: typeof raw.cwd === "string" ? raw.cwd : undefined,
			};
		}
	}
	return null;
}

export default function modalBackendExtension(
	pi: ExtensionAPI,
	options?: ModalBackendExtensionOptions,
): void {
	const env = options?.env ?? process.env;
	const packageRoot = resolvePackageRoot();
	const bridge = options?.bridge ?? new ModalBridgeClient({ packageRoot, env });

	let lastCtx: ExtensionContext | null = null;
	let currentCwd = path.resolve(process.cwd());
	let projectTrusted = false;
	let sessionOverrides: ModalConfigOverrides = {};
	let loadedConfig: LoadedModalConfig = loadModalConfig(currentCwd, env, sessionOverrides, {
		trustedProject: projectTrusted,
	});
	const hostTools = new HostToolToggleManager(loadedConfig.config.hostOnlyTools);
	let mode: ModalMode = loadedConfig.config.defaultMode;
	let subagentStatus: SubagentRegistrationResult = {
		status: "unavailable",
		command: path.join(packageRoot, "bin", "pi-modal-worker"),
	};

	const telemetry = new ModalTelemetry({
		initialSpec: {
			cpu: loadedConfig.config.cpu,
			memoryMb: loadedConfig.config.memoryMb,
			gpu: loadedConfig.config.gpu,
		},
		widgetEnabled: loadedConfig.config.widget,
	});

	let widgetTicker: ReturnType<typeof setInterval> | null = null;

	const emitCommandMessage = (
		ctx: ExtensionContext | null,
		message: string,
		level: "info" | "warning" | "error" = "info",
	): void => {
		if (ctx?.hasUI) {
			safeNotify(ctx, message, level);
			return;
		}
		try {
			pi.sendMessage({
				customType: "pi-modal",
				content: message,
				display: true,
			});
		} catch {
			// Ignore if session messaging is unavailable in teardown/mock contexts.
		}
	};

	const persistSessionState = (): void => {
		try {
			pi.appendEntry(STATE_ENTRY_TYPE, {
				mode,
				sessionOverrides: structuredClone(sessionOverrides),
				projectTrusted,
				cwd: currentCwd,
			});
		} catch {
			// Ignore if session persistence is unavailable.
		}
	};

	const refreshUi = (ctx: ExtensionContext | null = lastCtx): void => {
		safeSetStatus(ctx, telemetry.formatFooterStatus());
		const snap = telemetry.getSnapshot();
		if (snap.mode === "off" || !snap.widgetEnabled) {
			safeSetWidget(ctx, undefined);
			return;
		}
		safeSetWidget(ctx, () => ({
			render(width: number): string[] {
				return telemetry.formatWidgetLines(undefined, width) ?? [];
			},
			invalidate(): void {},
		}));
	};

	const syncTicker = (): void => {
		const shouldTick = telemetry.isBillingActive() && mode !== "off" && lastCtx?.hasUI === true;
		if (shouldTick && !widgetTicker) {
			widgetTicker = setInterval(() => {
				if (!lastCtx || !telemetry.isBillingActive()) {
					if (widgetTicker) {
						clearInterval(widgetTicker);
						widgetTicker = null;
					}
					return;
				}
				refreshUi(lastCtx);
			}, 1000);
			widgetTicker.unref();
		} else if (!shouldTick && widgetTicker) {
			clearInterval(widgetTicker);
			widgetTicker = null;
		}
	};

	const disposeSubagent = (): void => {
		if (subagentStatus.status === "registered" && subagentStatus.dispose) {
			try {
				subagentStatus.dispose();
			} catch {
				// Ignore disposal failures during session transition/shutdown.
			}
		}
	};

	const reloadConfig = (cwd: string): LoadedModalConfig => {
		const resolvedCwd = path.resolve(cwd);
		if (resolvedCwd !== currentCwd) {
			currentCwd = resolvedCwd;
			projectTrusted = false;
		}
		loadedConfig = loadModalConfig(resolvedCwd, env, sessionOverrides, {
			trustedProject: projectTrusted,
		});
		hostTools.setHostOnlyTools(loadedConfig.config.hostOnlyTools);
		telemetry.update({
			cpu: loadedConfig.config.cpu,
			memoryMb: loadedConfig.config.memoryMb,
			gpu: loadedConfig.config.gpu,
			ports: loadedConfig.config.ports,
			volumes: loadedConfig.config.volumes,
			widgetEnabled: loadedConfig.config.widget,
		});
		return loadedConfig;
	};

	const getLocalCwd = (fallbackCwd?: string): string => {
		return fallbackCwd || lastCtx?.cwd || process.cwd();
	};

	const ensureBridgeReady = async (localCwd: string): Promise<void> => {
		await bridge.ensureConfigured(localCwd, mode, loadedConfig.config);
	};

	const unsubscribeState = bridge.onStateEvent((ev) => {
		telemetry.update({
			state: ev.state,
			activity: ev.activity,
			cpu: ev.cpu,
			memoryMb: ev.memoryMb,
			gpu: ev.gpu,
			ports: ev.ports,
			volumes: ev.volumes,
			tunnels: ev.tunnels,
			sandboxId: ev.sandboxId,
			snapshotImageId: ev.snapshotImageId,
		});
		syncTicker();
		refreshUi(lastCtx);
	});

	pi.registerFlag("modal", {
		description: "Initial Modal backend mode: off | bash | full",
		type: "string",
	});

	registerModalTools(pi, {
		getMode: () => mode,
		getConfig: () => loadedConfig.config,
		getCwd: getLocalCwd,
		getBridge: () => bridge,
		ensureBridgeReady,
	});

	pi.on("user_bash", async (event, ctx) => {
		lastCtx = ctx;
		const localCwd = getLocalCwd(ctx.cwd);
		const decision = resolveBashRouting(event.command, mode, loadedConfig.config, {
			allowLocalDirective: true,
		});

		if (decision.target === "local") {
			if (decision.command !== event.command) {
				const localOps = createLocalBashOperations();
				return {
					operations: {
						exec: (_cmd, cwd, opts) => localOps.exec(decision.command, cwd, opts),
					},
				};
			}
			return undefined;
		}

		await ensureBridgeReady(localCwd);
		const remoteOps = createModalBashOperations({
			bridge,
			localCwd,
			mode,
		});
		return {
			operations: {
				exec: (_cmd, cwd, opts) => remoteOps.exec(decision.command, cwd, opts),
			},
		};
	});

	pi.on("before_agent_start", async (event) => {
		if (mode === "off") return undefined;

		// Keep the appended system prompt strictly static per mode so KV prompt caching stays warm
		// across compute scaling, tunnel creation, and volume updates.
		const allowLlmLocal = Boolean(loadedConfig.config.allowLlmLocalDirective);
		const bashDirectiveSentence = allowLlmLocal
			? " Prefix a bash command with `@local ` to run locally or `@modal ` to force Modal."
			: " Prefix a bash command with `@modal ` to force Modal execution.";
		const fullDirectiveSentence = allowLlmLocal
			? " Prefix a bash command with `@local ` to force local execution."
			: "";

		const note =
			mode === "bash"
				? [
						`\n\n[Modal Backend active: mode=bash, remote workspace=${GUEST_WORKSPACE}]`,
						"- `bash` commands execute inside an ephemeral Modal Linux sandbox with automatic workspace delta sync before/after each command.",
						`- \`read\`/\`write\`/\`edit\`/\`ls\`/\`find\`/\`grep\` operate on local disk.${bashDirectiveSentence}`,
					].join("\n")
				: [
						`\n\n[Modal Backend active: mode=full, remote workspace=${GUEST_WORKSPACE}]`,
						`- All built-in tools (\`bash\`, \`read\`, \`write\`, \`edit\`, \`ls\`, \`find\`, \`grep\`) execute inside the Modal sandbox at ${GUEST_WORKSPACE}.`,
						`- Changes stay in the remote sandbox until \`/modal pull\` or \`/modal off pull\`.${fullDirectiveSentence}`,
					].join("\n");

		return { systemPrompt: event.systemPrompt + note };
	});

	pi.on("session_start", async (event, ctx) => {
		lastCtx = ctx;
		const reason = event?.reason;
		const nextCwd = path.resolve(ctx.cwd || process.cwd());
		const cwdChanged = nextCwd !== currentCwd;
		currentCwd = nextCwd;

		const flagVal = pi.getFlag("modal");
		const hasModalFlag = typeof flagVal === "string" && flagVal.trim().length > 0;

		if (reason === "reload" || reason === "resume") {
			const restored = readLatestPersistedState(ctx);
			if (restored) {
				sessionOverrides = restored.sessionOverrides;
				const sameCwd = !restored.cwd || path.resolve(restored.cwd) === nextCwd;
				projectTrusted = sameCwd ? restored.projectTrusted : false;
				reloadConfig(nextCwd);
				mode = restored.mode ?? loadedConfig.config.defaultMode;
			} else {
				sessionOverrides = {};
				if (cwdChanged) {
					projectTrusted = false;
				}
				reloadConfig(nextCwd);
				mode = hasModalFlag
					? normalizeMode(flagVal, loadedConfig.config.defaultMode)
					: loadedConfig.config.defaultMode;
			}
		} else {
			sessionOverrides = {};
			projectTrusted = false;
			reloadConfig(nextCwd);
			if (reason === "startup" || reason === "new" || reason === undefined) {
				telemetry.reset({
					cpu: loadedConfig.config.cpu,
					memoryMb: loadedConfig.config.memoryMb,
					gpu: loadedConfig.config.gpu,
				});
			}
			mode = hasModalFlag
				? normalizeMode(flagVal, loadedConfig.config.defaultMode)
				: loadedConfig.config.defaultMode;
		}

		telemetry.update({
			mode,
			cpu: loadedConfig.config.cpu,
			memoryMb: loadedConfig.config.memoryMb,
			gpu: loadedConfig.config.gpu,
			ports: loadedConfig.config.ports,
			volumes: loadedConfig.config.volumes,
			widgetEnabled: loadedConfig.config.widget,
		});

		if (mode === "full") {
			hostTools.hideForFullMode(pi, loadedConfig.config.hostOnlyTools);
		} else {
			hostTools.restore(pi);
		}

		disposeSubagent();
		subagentStatus = registerModalSubagentIfSafe(pi, nextCwd, env, packageRoot);

		for (const warning of loadedConfig.trustWarnings) {
			safeNotify(ctx, warning, "warning");
		}
		if (
			loadedConfig.untrustedProjectKeys.length > 0 &&
			!loadedConfig.trustWarnings.some((w) => w.includes("/modal trust"))
		) {
			safeNotify(
				ctx,
				`Untrusted project config ignored: ${loadedConfig.untrustedProjectKeys.join(", ")}. Run /modal trust to enable project .pi/modal.json settings for this session.`,
				"warning",
			);
		}

		syncTicker();
		refreshUi(ctx);
	});

	pi.on("session_shutdown", async (event) => {
		const snap = telemetry.getSnapshot();
		unsubscribeState();
		lastCtx = null;
		if (widgetTicker) {
			clearInterval(widgetTicker);
			widgetTicker = null;
		}
		hostTools.restore(pi);
		disposeSubagent();
		if (bridge.isRunning()) {
			const { bundle } = await bridge.review(true);
			if (bundle) console.error("Modal recovery bundle:", bundle);
		}

		const shouldPullOnReload =
			event?.reason === "reload" &&
			mode === "full" &&
			(snap.state === "running" || snap.state === "hibernated");

		if (shouldPullOnReload) {
			try {
				await bridge.stopAndClose(true);
			} catch {
				try {
					await bridge.stopAndClose(false);
				} catch {
					// Best-effort cleanup during reload shutdown.
				}
			}
		} else {
			await bridge.stopAndClose(false);
		}

		telemetry.update({ mode: "off", state: "cold", activity: null, tunnels: {} });
	});

	pi.registerCommand("modal", {
		description:
			"Control Modal cloud sandbox backend (off|bash|full|status|widget|doctor|rules|trust|scale|gpu|tunnel|volume|push|pull|hibernate|stop)",
		getArgumentCompletions: (argumentPrefix: string) => {
			const trimmed = argumentPrefix.trim();
			const hasTrailingSpace = /\s$/.test(argumentPrefix);
			const tokens = trimmed ? trimmed.split(/\s+/) : [];

			if (tokens.length === 0 || (tokens.length === 1 && !hasTrailingSpace)) {
				const prefix = (tokens[0] ?? "").toLowerCase();
				return MODAL_SUBCOMMANDS.filter((item) => item.value.startsWith(prefix)).map(
					(item) => ({
						value: item.value,
						label: item.value,
						description: item.description,
					}),
				);
			}

			const sub = tokens[0]?.toLowerCase() ?? "";
			const expectingSecondToken =
				tokens.length === 1 || (tokens.length === 2 && !hasTrailingSpace);
			if (!expectingSecondToken) {
				return null;
			}
			const argPrefix = (hasTrailingSpace ? "" : (tokens[1] ?? "")).toLowerCase();

			if (sub === "off" && tokens.length <= 2) {
				return ["save", "pull", "discard"]
					.filter((v) => v.startsWith(argPrefix))
					.map((v) => ({ value: `off ${v}`, label: v }));
			}
			if (sub === "widget") {
				return ["on", "off"]
					.filter((v) => v.startsWith(argPrefix))
					.map((v) => ({ value: `widget ${v}`, label: v }));
			}
			if (sub === "gpu") {
				return GPU_COMPLETIONS.filter((v) => v.toLowerCase().startsWith(argPrefix)).map(
					(v) => ({ value: `gpu ${v}`, label: v }),
				);
			}
			if (sub === "tunnel") {
				return ["list", "add", "rm"]
					.filter((v) => v.startsWith(argPrefix))
					.map((v) => ({ value: `tunnel ${v}`, label: v }));
			}
			if (sub === "volume") {
				return ["list", "add", "rm"]
					.filter((v) => v.startsWith(argPrefix))
					.map((v) => ({ value: `volume ${v}`, label: v }));
			}
			return null;
		},
		handler: async (args, ctx) => {
			lastCtx = ctx;
			const localCwd = getLocalCwd(ctx.cwd);
			const tokens = args.trim().split(/\s+/).filter(Boolean);
			const sub = (tokens[0] ?? "status").toLowerCase();
			const arg1 = tokens[1];
			const arg2 = tokens[2];

			const applyReconfigureIfRunning = async (
				patch: Parameters<ModalBridgeClient["reconfigure"]>[0],
			): Promise<string> => {
				if (!bridge.isRunning()) {
					return "Saved for next sandbox boot.";
				}
				const status = await bridge.reconfigure(patch);
				if (status.hotSwapped) {
					return "Hot-swapped running sandbox via filesystem snapshot.";
				}
				return `Updated sandbox config (state=${status.state}).`;
			};

			if (sub === "trust") {
				const resolvedLocalCwd = path.resolve(localCwd);
				currentCwd = resolvedLocalCwd;
				projectTrusted = true;
				reloadConfig(resolvedLocalCwd);
				persistSessionState();

				if (mode === "full") {
					hostTools.hideForFullMode(pi, loadedConfig.config.hostOnlyTools);
				}

				let bridgeNote = "";
				if (bridge.isRunning()) {
					try {
						await bridge.configure(resolvedLocalCwd, mode, loadedConfig.config);
						bridgeNote = " Synced running bridge.";
					} catch (err) {
						const message = err instanceof Error ? err.message : String(err);
						syncTicker();
						refreshUi(ctx);
						emitCommandMessage(
							ctx,
							`Trusted project config, but failed to sync bridge: ${message}`,
							"warning",
						);
						return;
					}
				}

				syncTicker();
				refreshUi(ctx);
				const summary = loadedConfig.projectConfigLoaded
					? `Trusted project config (${loadedConfig.projectConfigPath}) for this session.${bridgeNote}`
					: `Marked project ${resolvedLocalCwd} trusted for this session (no .pi/modal.json found).${bridgeNote}`;
				emitCommandMessage(ctx, summary);
				for (const warning of loadedConfig.trustWarnings) {
					emitCommandMessage(ctx, warning, "warning");
				}
				return;
			}

			if (sub === "review") {
				const list = !arg1 || arg1 === "list";
				const fetchPath = args.trim().match(/^review\s+fetch\s+\w+\s+(.+)$/)?.[1];
				const valid = list ? !arg2 : arg2 && /^\w+$/.test(arg2) && (fetchPath || ((arg1 === "diff" || arg1 === "apply") && tokens.length === 3));
				if (!valid) return safeNotify(ctx, "Usage: /modal review [list|diff <id>|apply <id>|fetch <id> <path>]", "warning");
				const result = await pi.exec(path.join(packageRoot, "bin", "pi-modal-worker"), list ? ["--reviews"] : fetchPath ? ["--fetch", arg2!, fetchPath] : [`--${arg1}`, arg2!], { cwd: localCwd, timeout: 60000 });
				const message = result.code === 0 ? result.stdout.trim() || "No pending reviews." : result.stderr.trim() || "Review failed.";
				if (ctx.hasUI) safeNotify(ctx, message, result.code === 0 ? "info" : "error");
				else console.error(message);
				return;
			}

			if (sub === "off") {
				if (bridge.isRunning()) {
					try {
						const { changes } = await bridge.review();
						if (changes) {
							const choice = arg1?.replace(/^--/, "") ?? (ctx.hasUI
								? await ctx.ui.select(`${changes} pending workspace changes`, ["save", "pull", "discard"])
								: "save");
							if (choice === "pull") await bridge.syncPull();
							else if (choice === "save") emitCommandMessage(ctx, "Review: " + (await bridge.review(true)).bundle);
							else if (choice !== "discard") return;
						}
					} catch (err) {
						emitCommandMessage(ctx, "Sandbox kept running: " + String(err), "error");
						return;
					}
				}

				await bridge.stopAndClose(false);
				mode = "off";
				persistSessionState();
				hostTools.restore(pi);
				telemetry.update({ mode: "off", state: "cold", activity: null, tunnels: {} });
				syncTicker();
				refreshUi(ctx);
				emitCommandMessage(ctx, "Modal backend disabled (mode=off).");
				return;
			}

			if (sub === "bash" || sub === "full") {
				const prevMode = mode;
				mode = sub;
				reloadConfig(localCwd);
				persistSessionState();
				telemetry.update({ mode });

				if (mode === "full") {
					const hidden = hostTools.hideForFullMode(pi, loadedConfig.config.hostOnlyTools);
					if (hidden.length > 0) {
						emitCommandMessage(
							ctx,
							`Modal mode=full enabled (hid ${hidden.length} host-only FS tools; restored on exit).`,
						);
					} else {
						emitCommandMessage(ctx, "Modal mode=full enabled.");
					}
				} else {
					hostTools.restore(pi);
					emitCommandMessage(
						ctx,
						prevMode === "full"
							? "Modal mode=bash enabled (restored host FS tools)."
							: "Modal mode=bash enabled.",
					);
				}

				if (bridge.isRunning()) {
					try {
						await bridge.configure(localCwd, mode, loadedConfig.config);
					} catch (err) {
						const message = err instanceof Error ? err.message : String(err);
						emitCommandMessage(ctx, `Failed to sync mode to bridge: ${message}`, "warning");
					}
				}
				syncTicker();
				refreshUi(ctx);
				return;
			}

			if (sub === "widget") {
				const nextWidget =
					arg1?.toLowerCase() === "on"
						? true
						: arg1?.toLowerCase() === "off"
							? false
							: !loadedConfig.config.widget;
				sessionOverrides = { ...sessionOverrides, widget: nextWidget };
				reloadConfig(localCwd);
				persistSessionState();
				syncTicker();
				refreshUi(ctx);
				emitCommandMessage(ctx, `Modal TUI widget ${nextWidget ? "enabled" : "disabled"}.`);
				return;
			}

			if (sub === "status") {
				let liveStatusLine = "";
				if (bridge.isRunning()) {
					try {
						const st = await bridge.status();
						if (st.sandboxId) liveStatusLine = `sandboxId=${st.sandboxId}`;
					} catch (err) {
						const message = err instanceof Error ? err.message : String(err);
						liveStatusLine = `bridge error: ${message}`;
					}
				}
				const snap = telemetry.getSnapshot();
				const lines = [
					`Modal backend: mode=${snap.mode} state=${snap.state}`,
					`Compute: ${formatComputeSpec(snap.spec)} (idle=${loadedConfig.config.idleTimeoutSec}s, timeout=${loadedConfig.config.sandboxTimeoutSec}s)`,
					`Session usage: active=${formatDuration(snap.activeUptimeMs)} est=${formatCostUsd(snap.estimatedCostUsd, hasUnknownGpuRate(snap.spec.gpu))} (${snap.segmentsCount} segment${snap.segmentsCount === 1 ? "" : "s"})`,
					`Widget: ${snap.widgetEnabled ? "on" : "off"}`,
				];
				if (liveStatusLine) lines.push(`Bridge: ${liveStatusLine}`);
				if (snap.snapshotImageId) lines.push(`Snapshot: ${snap.snapshotImageId}`);
				if (snap.activity) lines.push(`Activity: ${snap.activity}`);

				const tunnelEntries = Object.entries(snap.tunnels);
				if (tunnelEntries.length > 0) {
					lines.push(
						`Tunnels: ${tunnelEntries.map(([port, url]) => `${port} -> ${url}`).join(", ")}`,
					);
				} else if (loadedConfig.config.ports.length > 0) {
					lines.push(`Configured ports: ${loadedConfig.config.ports.join(", ")} (not live yet)`);
				}

				const volEntries = Object.entries(loadedConfig.config.volumes);
				if (volEntries.length > 0) {
					lines.push(
						`Volumes: ${volEntries.map(([mount, name]) => `${name}:${mount}`).join(", ")}`,
					);
				}
				if (loadedConfig.untrustedProjectKeys.length > 0) {
					lines.push(
						`Project trust: untrusted (ignored: ${loadedConfig.untrustedProjectKeys.join(", ")}; run /modal trust)`,
					);
				} else if (loadedConfig.projectConfigLoaded) {
					lines.push(`Project trust: ${loadedConfig.projectTrusted ? "trusted" : "default"}`);
				}
				if (loadedConfig.trustWarnings.length > 0) {
					lines.push(`Trust warnings: ${loadedConfig.trustWarnings.length} (run /modal doctor)`);
				}
				emitCommandMessage(ctx, lines.join("\n"));
				refreshUi(ctx);
				return;
			}

			if (sub === "doctor") {
				reloadConfig(localCwd);
				const result = await runModalDoctor({
					loadedConfig,
					subagentStatus,
					env,
					packageRoot,
				});
				emitCommandMessage(ctx, result.report, result.ok ? "info" : "warning");
				return;
			}

			if (sub === "rules") {
				const cfg = loadedConfig.config;
				const lines = [
					`Modal routing rules (current mode=${mode}):`,
					"- User directives (!bash): prefix command with `@local ` / `#local ` or `@modal ` / `#modal `",
					`- LLM @local directive: ${cfg.allowLlmLocalDirective ? "ENABLED (personal config)" : "blocked (user !bash only)"}`,
					`- Local prefixes (${cfg.localCommandPrefixes.length}): ${cfg.localCommandPrefixes.map((p) => JSON.stringify(p)).join(", ")}`,
					`- Local regexes (${cfg.localCommandRegexes.length}): ${cfg.localCommandRegexes.length > 0 ? cfg.localCommandRegexes.join(", ") : "(none)"}`,
					`- Sync secrets (.env): ${cfg.syncDotEnv ? "ENABLED (personal config)" : "blocked (default)"}`,
					`- Allow $HOME sync: ${cfg.allowHomeDirSync ? "ENABLED (personal config)" : "blocked (default)"}`,
				];
				emitCommandMessage(ctx, lines.join("\n"));
				return;
			}

			if (sub === "scale") {
				if (!arg1) {
					emitCommandMessage(ctx, "Usage: /modal scale <cpu> [memoryMb]", "warning");
					return;
				}
				const cpu = Number(arg1);
				if (
					!Number.isFinite(cpu) ||
					cpu < CONFIG_BOUNDS.cpu.min ||
					cpu > CONFIG_BOUNDS.cpu.max
				) {
					emitCommandMessage(
						ctx,
						`Invalid CPU value (must be ${CONFIG_BOUNDS.cpu.min}..${CONFIG_BOUNDS.cpu.max}): ${arg1}`,
						"error",
					);
					return;
				}
				let memoryMb: number | undefined;
				if (arg2 !== undefined) {
					const parsedMem = Number(arg2);
					if (
						!Number.isFinite(parsedMem) ||
						parsedMem < CONFIG_BOUNDS.memoryMb.min ||
						parsedMem > CONFIG_BOUNDS.memoryMb.max
					) {
						emitCommandMessage(
							ctx,
							`Invalid memoryMb value (must be ${CONFIG_BOUNDS.memoryMb.min}..${CONFIG_BOUNDS.memoryMb.max}): ${arg2}`,
							"error",
						);
						return;
					}
					memoryMb = Math.round(parsedMem);
				}

				const prevOverrides = structuredClone(sessionOverrides);
				sessionOverrides = {
					...sessionOverrides,
					cpu,
					...(memoryMb !== undefined ? { memoryMb } : {}),
				};
				reloadConfig(localCwd);

				try {
					const note = await applyReconfigureIfRunning({
						cpu: loadedConfig.config.cpu,
						memoryMb: loadedConfig.config.memoryMb,
					});
					persistSessionState();
					refreshUi(ctx);
					emitCommandMessage(
						ctx,
						`Modal compute scaled to ${formatComputeSpec({
							cpu: loadedConfig.config.cpu,
							memoryMb: loadedConfig.config.memoryMb,
							gpu: loadedConfig.config.gpu,
						})}. ${note}`,
					);
				} catch (err) {
					sessionOverrides = prevOverrides;
					reloadConfig(localCwd);
					refreshUi(ctx);
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `Scale failed: ${message}`, "error");
				}
				return;
			}

			if (sub === "gpu") {
				if (!arg1) {
					emitCommandMessage(
						ctx,
						`Current GPU: ${loadedConfig.config.gpu ?? "off"}. Usage: /modal gpu <type|off>`,
					);
					return;
				}
				if (!isValidGpuSpec(arg1)) {
					emitCommandMessage(
						ctx,
						`Invalid GPU spec "${arg1}". Supported: off, ${GPU_COMPLETIONS.slice(1).join(", ")} (optional :1..:8 count).`,
						"error",
					);
					return;
				}
				const nextGpu = normalizeGpu(arg1);
				const prevOverrides = structuredClone(sessionOverrides);
				const minutes = arg2 === undefined ? undefined : Number(arg2);
				if (minutes !== undefined && (!Number.isSafeInteger(minutes) || minutes < 1 || minutes > 1440)) {
					safeNotify(ctx, "Duration must be 1–1440 whole minutes.", "error");
					return;
				}
				const patch = { gpu: nextGpu, ...(minutes === undefined ? {} : { sandboxTimeoutSec: minutes * 60 }) };
				const rate = computeRatePerSec({ ...loadedConfig.config, gpu: nextGpu });
				const known = !nextGpu || Object.hasOwn(MODAL_GPU_RATES_PER_SEC, nextGpu.split(":")[0].toUpperCase());
				const quote = known ? formatCostUsd(rate * 3600) + "/hour" + (minutes ? ", " + formatCostUsd(rate * minutes * 60) + " for " + minutes + " min" : "") : "GPU price unknown";
				if (nextGpu && ctx.hasUI && !(await ctx.ui.confirm("Set GPU: " + nextGpu, quote))) return;

				try {
					const note = await applyReconfigureIfRunning(patch);
					sessionOverrides = { ...sessionOverrides, ...patch };
					reloadConfig(localCwd);
					persistSessionState();
					refreshUi(ctx);
					safeNotify(ctx, `Modal GPU set to ${nextGpu ?? "off"}. ${quote}. ${note}`);
				} catch (err) {
					sessionOverrides = prevOverrides;
					reloadConfig(localCwd);
					refreshUi(ctx);
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `GPU update failed: ${message}`, "error");
				}
				return;
			}

			if (sub === "tunnel") {
				const action = (arg1 ?? "list").toLowerCase();
				if (action === "list") {
					if (bridge.isRunning()) {
						try {
							const res = await bridge.tunnelList();
							telemetry.update({ ports: res.ports, tunnels: res.tunnels });
							refreshUi(ctx);
							const entries = Object.entries(res.tunnels);
							if (entries.length === 0) {
								emitCommandMessage(
									ctx,
									res.ports.length > 0
										? `Configured ports: ${res.ports.join(", ")} (no live tunnel URLs yet)`
										: "No Modal tunnels configured. Use /modal tunnel add <port>.",
								);
							} else {
								emitCommandMessage(
									ctx,
									[
										"Active Modal HTTPS tunnels:",
										...entries.map(([port, url]) => `  :${port} -> ${url}`),
									].join("\n"),
								);
							}
							return;
						} catch (err) {
							const message = err instanceof Error ? err.message : String(err);
							emitCommandMessage(ctx, `Failed to list tunnels: ${message}`, "error");
							return;
						}
					}
					const ports = loadedConfig.config.ports;
					emitCommandMessage(
						ctx,
						ports.length > 0
							? `Configured tunnel ports (sandbox cold): ${ports.join(", ")}`
							: "No Modal tunnels configured. Use /modal tunnel add <port>.",
					);
					return;
				}

				if (action === "add" || action === "rm") {
					if (!arg2) {
						emitCommandMessage(ctx, `Usage: /modal tunnel ${action} <port>`, "warning");
						return;
					}
					const port = Number(arg2);
					if (!Number.isInteger(port) || port < 1 || port > 65535) {
						emitCommandMessage(ctx, `Invalid port number: ${arg2}`, "error");
						return;
					}

					const portSet = new Set(loadedConfig.config.ports);
					if (action === "add") {
						portSet.add(port);
					} else {
						portSet.delete(port);
					}
					const nextPorts = [...portSet].sort((a, b) => a - b);
					const prevOverrides = structuredClone(sessionOverrides);
					sessionOverrides = { ...sessionOverrides, ports: nextPorts };
					reloadConfig(localCwd);

					try {
						const note = await applyReconfigureIfRunning({ ports: nextPorts });
						persistSessionState();
						const snap = telemetry.getSnapshot();
						const url = snap.tunnels[String(port)];
						refreshUi(ctx);
						emitCommandMessage(
							ctx,
							action === "add"
								? `Added tunnel port ${port}.${url ? ` URL: ${url}` : ""} ${note}`
								: `Removed tunnel port ${port}. ${note}`,
						);
					} catch (err) {
						sessionOverrides = prevOverrides;
						reloadConfig(localCwd);
						refreshUi(ctx);
						const message = err instanceof Error ? err.message : String(err);
						emitCommandMessage(ctx, `Tunnel ${action} failed: ${message}`, "error");
					}
					return;
				}

				emitCommandMessage(ctx, "Usage: /modal tunnel [list|add <port>|rm <port>]", "warning");
				return;
			}

			if (sub === "volume") {
				const action = (arg1 ?? "list").toLowerCase();
				if (action === "list") {
					const entries = Object.entries(loadedConfig.config.volumes);
					if (entries.length === 0) {
						emitCommandMessage(
							ctx,
							"No persistent volumes configured. Use /modal volume add <name>:<mountPath>.",
						);
					} else {
						emitCommandMessage(
							ctx,
							[
								"Configured Modal volumes:",
								...entries.map(([mount, name]) => `  ${name} -> ${mount}`),
							].join("\n"),
						);
					}
					return;
				}

				if (action === "add") {
					if (!arg2 || !arg2.includes(":")) {
						emitCommandMessage(ctx, "Usage: /modal volume add <name>:<mountPath>", "warning");
						return;
					}
					const sep = arg2.indexOf(":");
					const volName = arg2.slice(0, sep).trim();
					const mountPath = normalizeMountPath(arg2.slice(sep + 1));
					if (!isValidVolumeName(volName) || !isValidMountPath(mountPath)) {
						emitCommandMessage(
							ctx,
							`Invalid volume mount "${arg2}". Name must match /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/ and mountPath must be an absolute path other than /, /workspace, or /tmp.`,
							"error",
						);
						return;
					}
					const nextVolumes = { ...loadedConfig.config.volumes, [mountPath]: volName };
					const prevOverrides = structuredClone(sessionOverrides);
					sessionOverrides = { ...sessionOverrides, volumes: nextVolumes };
					reloadConfig(localCwd);

					try {
						const note = await applyReconfigureIfRunning({ volumes: nextVolumes });
						persistSessionState();
						refreshUi(ctx);
						emitCommandMessage(ctx, `Mounted volume "${volName}" at ${mountPath}. ${note}`);
					} catch (err) {
						sessionOverrides = prevOverrides;
						reloadConfig(localCwd);
						refreshUi(ctx);
						const message = err instanceof Error ? err.message : String(err);
						emitCommandMessage(ctx, `Volume add failed: ${message}`, "error");
					}
					return;
				}

				if (action === "rm") {
					if (!arg2) {
						emitCommandMessage(ctx, "Usage: /modal volume rm <mountPath>", "warning");
						return;
					}
					const mountPath = normalizeMountPath(arg2);
					const nextVolumes = { ...loadedConfig.config.volumes };
					if (!(mountPath in nextVolumes)) {
						emitCommandMessage(ctx, `No volume mounted at ${mountPath}.`, "warning");
						return;
					}
					delete nextVolumes[mountPath];
					const prevOverrides = structuredClone(sessionOverrides);
					sessionOverrides = { ...sessionOverrides, volumes: nextVolumes };
					reloadConfig(localCwd);

					try {
						const note = await applyReconfigureIfRunning({ volumes: nextVolumes });
						persistSessionState();
						refreshUi(ctx);
						emitCommandMessage(ctx, `Removed volume mount ${mountPath}. ${note}`);
					} catch (err) {
						sessionOverrides = prevOverrides;
						reloadConfig(localCwd);
						refreshUi(ctx);
						const message = err instanceof Error ? err.message : String(err);
						emitCommandMessage(ctx, `Volume rm failed: ${message}`, "error");
					}
					return;
				}

				emitCommandMessage(
					ctx,
					"Usage: /modal volume [list|add <name>:<mountPath>|rm <mountPath>]",
					"warning",
				);
				return;
			}

			if (sub === "push") {
				try {
					await ensureBridgeReady(localCwd);
					const res = await bridge.syncPush();
					emitCommandMessage(
						ctx,
						formatBridgeSyncMessage("Push", res as Record<string, unknown>),
					);
				} catch (err) {
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `Modal push failed: ${message}`, "error");
				}
				return;
			}

			if (sub === "pull") {
				try {
					await ensureBridgeReady(localCwd);
					const res = await bridge.syncPull();
					emitCommandMessage(
						ctx,
						formatBridgeSyncMessage("Pull", res as Record<string, unknown>),
					);
				} catch (err) {
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `Modal pull failed: ${message}`, "error");
				}
				return;
			}

			if (sub === "hibernate") {
				if (!bridge.isRunning()) {
					emitCommandMessage(ctx, "Modal sandbox is already cold.");
					return;
				}
				try {
					const status = await bridge.hibernate();
					telemetry.update({
						state: status.state,
						snapshotImageId: status.snapshotImageId,
						activity: null,
						tunnels: {},
					});
					syncTicker();
					refreshUi(ctx);
					emitCommandMessage(
						ctx,
						`Modal sandbox hibernated${status.snapshotImageId ? ` (snapshot=${status.snapshotImageId})` : ""}.`,
					);
				} catch (err) {
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `Hibernate failed: ${message}`, "error");
				}
				return;
			}

			if (sub === "stop") {
				const shouldPull = arg1?.toLowerCase() === "pull" || arg1?.toLowerCase() === "--pull";
				if (!bridge.isRunning()) {
					telemetry.update({ state: "cold", activity: null, tunnels: {} });
					syncTicker();
					refreshUi(ctx);
					emitCommandMessage(ctx, "Modal sandbox is already stopped.");
					return;
				}
				try {
					if (!shouldPull && arg1?.replace(/^--/, "") !== "discard") {
						const { bundle } = await bridge.review(true);
						if (bundle) safeNotify(ctx, "Recovery bundle: " + bundle);
					}
					await bridge.stop(shouldPull);
					telemetry.update({ state: "cold", activity: null, tunnels: {} });
					syncTicker();
					refreshUi(ctx);
					emitCommandMessage(
						ctx,
						shouldPull ? "Modal sandbox pulled and stopped." : "Modal sandbox stopped.",
					);
				} catch (err) {
					const message = err instanceof Error ? err.message : String(err);
					emitCommandMessage(ctx, `Stop failed: ${message}`, "error");
				}
				return;
			}

			emitCommandMessage(ctx, buildUsageHelp(), "warning");
		},
	});
}
