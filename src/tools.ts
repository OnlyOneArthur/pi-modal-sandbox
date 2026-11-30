import {
	type BashOperations,
	createBashToolDefinition,
	createEditToolDefinition,
	createFindToolDefinition,
	createGrepToolDefinition,
	createLsToolDefinition,
	createReadToolDefinition,
	createWriteToolDefinition,
	DEFAULT_MAX_BYTES,
	type EditOperations,
	type ExtensionAPI,
	type FindOperations,
	formatSize,
	type GrepToolDetails,
	type LsOperations,
	type ReadOperations,
	truncateHead,
	type WriteOperations,
} from "@earendil-works/pi-coding-agent";
import type { ModalBridgeClient } from "./bridge-client.ts";
import { resolveBashRouting, toGuestPath } from "./routing.ts";
import {
	GUEST_WORKSPACE,
	HOST_FS_ONLY_TOOLS,
	type ModalConfig,
	type ModalMode,
} from "./types.ts";

export interface ModalToolRuntime {
	getMode: () => ModalMode;
	getConfig: () => ModalConfig;
	getCwd: (fallbackCwd?: string) => string;
	getBridge: () => ModalBridgeClient;
	ensureBridgeReady: (localCwd: string) => Promise<void>;
}

const HOST_FS_TOOL_SET = new Set<string>(HOST_FS_ONLY_TOOLS);

export class HostToolToggleManager {
	private hiddenTools: string[] = [];

	hideForFullMode(pi: Pick<ExtensionAPI, "getActiveTools" | "setActiveTools">): string[] {
		try {
			const active = pi.getActiveTools();
			const toHide = active.filter((name) => HOST_FS_TOOL_SET.has(name));
			if (toHide.length === 0) return [];
			if (this.hiddenTools.length === 0) {
				this.hiddenTools = toHide;
			} else {
				const merged = new Set([...this.hiddenTools, ...toHide]);
				this.hiddenTools = [...merged];
			}
			const nextActive = active.filter((name) => !HOST_FS_TOOL_SET.has(name));
			pi.setActiveTools(nextActive);
			return toHide;
		} catch {
			return [];
		}
	}

	restore(pi: Pick<ExtensionAPI, "getActiveTools" | "setActiveTools">): string[] {
		if (this.hiddenTools.length === 0) return [];
		const toRestore = [...this.hiddenTools];
		this.hiddenTools = [];
		try {
			const active = new Set(pi.getActiveTools());
			for (const name of toRestore) {
				active.add(name);
			}
			pi.setActiveTools([...active]);
		} catch {
			// Ignore if Pi is already shutting down.
		}
		return toRestore;
	}

	getHiddenTools(): readonly string[] {
		return this.hiddenTools;
	}
}

function collectWarnings(result: { warnings?: string[]; warning?: string | null }): string[] {
	const out: string[] = [];
	if (Array.isArray(result.warnings)) {
		for (const item of result.warnings) {
			if (typeof item === "string" && item.trim()) out.push(item.trim());
		}
	}
	if (typeof result.warning === "string" && result.warning.trim()) {
		if (!out.includes(result.warning.trim())) {
			out.push(result.warning.trim());
		}
	}
	return out;
}

export function createModalBashOperations(options: {
	bridge: ModalBridgeClient;
	localCwd: string;
	mode: ModalMode;
}): BashOperations {
	const { bridge, localCwd, mode } = options;
	return {
		exec: async (command, cwd, execOptions) => {
			const guestCwd = toGuestPath(localCwd, cwd);
			const env: Record<string, string> = {};
			if (execOptions.env) {
				for (const [key, val] of Object.entries(execOptions.env)) {
					if (val !== undefined && key.startsWith("PI_")) {
						env[key] = val;
					}
				}
			}

			const syncInBashMode = mode !== "full";
			const res = await bridge.execBash(
				{
					command,
					cwd: guestCwd,
					timeoutSec: execOptions.timeout,
					env: Object.keys(env).length > 0 ? env : undefined,
					syncPush: syncInBashMode,
					syncPull: syncInBashMode,
				},
				{
					onOutput: execOptions.onData,
					signal: execOptions.signal,
				},
			);

			for (const warning of collectWarnings(res)) {
				execOptions.onData(Buffer.from(`\n[pi-modal] ${warning}\n`, "utf-8"));
			}
			return { exitCode: typeof res.exitCode === "number" ? res.exitCode : 1 };
		},
	};
}

export function createModalReadOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
): ReadOperations {
	return {
		readFile: async (absolutePath) => {
			const res = await bridge.fsOp<{ contentB64?: string }>({
				op: "read",
				path: toGuestPath(localCwd, absolutePath),
			});
			return Buffer.from(res.contentB64 ?? "", "base64");
		},
		access: async (absolutePath) => {
			await bridge.fsOp({
				op: "access",
				path: toGuestPath(localCwd, absolutePath),
				mode: "r",
			});
		},
		detectImageMimeType: async (absolutePath) => {
			const res = await bridge.fsOp<{ mimeType?: string | null }>({
				op: "detect_mime",
				path: toGuestPath(localCwd, absolutePath),
			});
			return res.mimeType ?? null;
		},
	};
}

export function createModalWriteOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
): WriteOperations {
	return {
		writeFile: async (absolutePath, content) => {
			await bridge.fsOp({
				op: "write",
				path: toGuestPath(localCwd, absolutePath),
				contentB64: Buffer.from(content, "utf-8").toString("base64"),
			});
		},
		mkdir: async (dir) => {
			await bridge.fsOp({
				op: "mkdir",
				path: toGuestPath(localCwd, dir),
			});
		},
	};
}

export function createModalEditOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
): EditOperations {
	return {
		readFile: async (absolutePath) => {
			const res = await bridge.fsOp<{ contentB64?: string }>({
				op: "read",
				path: toGuestPath(localCwd, absolutePath),
			});
			return Buffer.from(res.contentB64 ?? "", "base64");
		},
		writeFile: async (absolutePath, content) => {
			await bridge.fsOp({
				op: "write",
				path: toGuestPath(localCwd, absolutePath),
				contentB64: Buffer.from(content, "utf-8").toString("base64"),
			});
		},
		access: async (absolutePath) => {
			await bridge.fsOp({
				op: "access",
				path: toGuestPath(localCwd, absolutePath),
				mode: "rw",
			});
		},
	};
}

export function createModalLsOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
): LsOperations {
	return {
		exists: async (absolutePath) => {
			const res = await bridge.fsOp<{ exists?: boolean }>({
				op: "ls",
				path: toGuestPath(localCwd, absolutePath),
			});
			return Boolean(res.exists);
		},
		stat: async (absolutePath) => {
			const guestPath = toGuestPath(localCwd, absolutePath);
			const res = await bridge.fsOp<{ exists?: boolean; isDirectory?: boolean }>({
				op: "ls",
				path: guestPath,
			});
			if (!res.exists) {
				throw new Error(`ENOENT: no such file or directory, stat '${guestPath}'`);
			}
			return { isDirectory: () => Boolean(res.isDirectory) };
		},
		readdir: async (absolutePath) => {
			const guestPath = toGuestPath(localCwd, absolutePath);
			const res = await bridge.fsOp<{
				exists?: boolean;
				isDirectory?: boolean;
				entries?: string[];
			}>({
				op: "ls",
				path: guestPath,
			});
			if (!res.exists) {
				throw new Error(`ENOENT: no such file or directory, scandir '${guestPath}'`);
			}
			if (!res.isDirectory) {
				throw new Error(`ENOTDIR: not a directory, scandir '${guestPath}'`);
			}
			return Array.isArray(res.entries) ? res.entries : [];
		},
	};
}

export function createModalFindOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
): FindOperations {
	return {
		exists: async (absolutePath) => {
			const res = await bridge.fsOp<{ exists?: boolean }>({
				op: "ls",
				path: toGuestPath(localCwd, absolutePath),
			});
			return Boolean(res.exists);
		},
		glob: async (pattern, searchCwd, options) => {
			const res = await bridge.fsOp<{ results?: string[] }>({
				op: "find",
				pattern,
				searchPath: toGuestPath(localCwd, searchCwd),
				ignore: options.ignore,
				limit: options.limit,
			});
			return Array.isArray(res.results) ? res.results : [];
		},
	};
}

export function registerModalTools(pi: ExtensionAPI, runtime: ModalToolRuntime): void {
	const initCwd = process.cwd();
	const baseRead = createReadToolDefinition(initCwd);
	const baseWrite = createWriteToolDefinition(initCwd);
	const baseEdit = createEditToolDefinition(initCwd);
	const baseBash = createBashToolDefinition(initCwd);
	const baseLs = createLsToolDefinition(initCwd);
	const baseFind = createFindToolDefinition(initCwd);
	const baseGrep = createGrepToolDefinition(initCwd);

	pi.registerTool({
		...baseRead,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createReadToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteRead = createReadToolDefinition(GUEST_WORKSPACE, {
				operations: createModalReadOperations(runtime.getBridge(), localCwd),
			});
			return remoteRead.execute(
				toolCallId,
				{ ...params, path: toGuestPath(localCwd, params.path) },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseWrite,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createWriteToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteWrite = createWriteToolDefinition(GUEST_WORKSPACE, {
				operations: createModalWriteOperations(runtime.getBridge(), localCwd),
			});
			return remoteWrite.execute(
				toolCallId,
				{ ...params, path: toGuestPath(localCwd, params.path) },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseEdit,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createEditToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteEdit = createEditToolDefinition(GUEST_WORKSPACE, {
				operations: createModalEditOperations(runtime.getBridge(), localCwd),
			});
			return remoteEdit.execute(
				toolCallId,
				{ ...params, path: toGuestPath(localCwd, params.path) },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseBash,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			const mode = runtime.getMode();
			const decision = resolveBashRouting(params.command, mode, runtime.getConfig());

			if (decision.target === "local") {
				return createBashToolDefinition(localCwd).execute(
					toolCallId,
					{ ...params, command: decision.command },
					signal,
					onUpdate,
					ctx,
				);
			}

			await runtime.ensureBridgeReady(localCwd);
			const remoteBash = createBashToolDefinition(GUEST_WORKSPACE, {
				operations: createModalBashOperations({
					bridge: runtime.getBridge(),
					localCwd,
					mode,
				}),
			});
			return remoteBash.execute(
				toolCallId,
				{ ...params, command: decision.command },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseLs,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createLsToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteLs = createLsToolDefinition(GUEST_WORKSPACE, {
				operations: createModalLsOperations(runtime.getBridge(), localCwd),
			});
			return remoteLs.execute(
				toolCallId,
				{ ...params, path: toGuestPath(localCwd, params.path ?? ".") },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseFind,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createFindToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteFind = createFindToolDefinition(GUEST_WORKSPACE, {
				operations: createModalFindOperations(runtime.getBridge(), localCwd),
			});
			return remoteFind.execute(
				toolCallId,
				{ ...params, path: toGuestPath(localCwd, params.path ?? ".") },
				signal,
				onUpdate,
				{ ...ctx, cwd: GUEST_WORKSPACE },
			);
		},
	});

	pi.registerTool({
		...baseGrep,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return createGrepToolDefinition(localCwd).execute(
					toolCallId,
					params,
					signal,
					onUpdate,
					ctx,
				);
			}
			await runtime.ensureBridgeReady(localCwd);
			const limit = Math.max(1, params.limit ?? 100);
			const res = await runtime.getBridge().fsOp<{
				lines?: string[];
				matchLimitReached?: boolean;
				linesTruncated?: boolean;
			}>({
				op: "grep",
				pattern: params.pattern,
				searchPath: toGuestPath(localCwd, params.path ?? "."),
				glob: params.glob,
				ignoreCase: Boolean(params.ignoreCase),
				literal: Boolean(params.literal),
				context: params.context ?? 0,
				limit,
			});

			const lines = Array.isArray(res.lines) ? res.lines : [];
			if (lines.length === 0) {
				return {
					content: [{ type: "text", text: "No matches found" }],
					details: undefined,
				};
			}

			const truncation = truncateHead(lines.join("\n"), { maxLines: Number.MAX_SAFE_INTEGER });
			let output = truncation.content;
			const details: GrepToolDetails = {};
			const notices: string[] = [];

			if (res.matchLimitReached) {
				notices.push(
					`${limit} matches limit reached. Use limit=${limit * 2} for more, or refine pattern`,
				);
				details.matchLimitReached = limit;
			}
			if (truncation.truncated) {
				notices.push(`${formatSize(DEFAULT_MAX_BYTES)} limit reached`);
				details.truncation = truncation;
			}
			if (res.linesTruncated) {
				notices.push("Some lines truncated to 500 chars. Use read tool to inspect full lines");
				details.linesTruncated = true;
			}
			if (notices.length > 0) {
				output += `\n\n[${notices.join(". ")}]`;
			}

			return {
				content: [{ type: "text", text: output }],
				details: Object.keys(details).length > 0 ? details : undefined,
			};
		},
	});
}
