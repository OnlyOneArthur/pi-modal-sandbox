import * as path from "node:path";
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
	type LsToolDetails,
	type ReadOperations,
	type ReadToolDetails,
	truncateHead,
	type WriteOperations,
} from "@earendil-works/pi-coding-agent";
import type { ModalBridgeClient } from "./bridge-client.ts";
import { resolveBashRouting, toGuestPath } from "./routing.ts";
import {
	type BridgeExecBashResult,
	type BridgeFsLsResult,
	type BridgeFsStatResult,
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

const ALLOWED_PI_ENV_KEYS = new Set<string>([
	"PI_SESSION_ID",
	"PI_PROVIDER",
	"PI_MODEL",
	"PI_REASONING_LEVEL",
]);

const DEFAULT_LS_LIMIT = 500;
const MAX_LOCAL_TOOL_CACHE_ENTRIES = 8;

export class HostToolToggleManager {
	private hiddenTools: string[] = [];
	private hostOnlyTools: Set<string>;

	constructor(hostOnlyTools: readonly string[] = HOST_FS_ONLY_TOOLS) {
		this.hostOnlyTools = new Set(hostOnlyTools);
	}

	setHostOnlyTools(hostOnlyTools: readonly string[]): void {
		this.hostOnlyTools = new Set(hostOnlyTools);
	}

	hideForFullMode(
		pi: Pick<ExtensionAPI, "getActiveTools" | "setActiveTools">,
		hostOnlyTools?: readonly string[],
	): string[] {
		const toolSet = hostOnlyTools ? new Set(hostOnlyTools) : this.hostOnlyTools;
		try {
			const active = pi.getActiveTools();
			const toHide = active.filter((name) => toolSet.has(name));
			if (toHide.length === 0) return [];
			if (this.hiddenTools.length === 0) {
				this.hiddenTools = toHide;
			} else {
				const merged = new Set([...this.hiddenTools, ...toHide]);
				this.hiddenTools = [...merged];
			}
			const nextActive = active.filter((name) => !toolSet.has(name));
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
			if (typeof item === "string") {
				const trimmed = item.trim();
				if (trimmed && !out.includes(trimmed)) {
					out.push(trimmed);
				}
			}
		}
	}
	if (typeof result.warning === "string") {
		const trimmed = result.warning.trim();
		if (trimmed && !out.includes(trimmed)) {
			out.push(trimmed);
		}
	}
	return out;
}

function throwIfAborted(signal?: AbortSignal): void {
	if (signal?.aborted) {
		throw new Error("Operation aborted");
	}
}

export function createModalBashOperations(options: {
	bridge: ModalBridgeClient;
	localCwd: string;
	mode: ModalMode;
}): BashOperations {
	const { bridge, localCwd, mode } = options;
	return {
		exec: async (command, cwd, execOptions) => {
			if (execOptions.signal?.aborted) {
				throw new Error("aborted");
			}

			const guestCwd = toGuestPath(localCwd, cwd);
			const env: Record<string, string> = {};
			if (execOptions.env) {
				for (const [key, val] of Object.entries(execOptions.env)) {
					if (val !== undefined && ALLOWED_PI_ENV_KEYS.has(key)) {
						env[key] = val;
					}
				}
			}

			const syncInBashMode = mode !== "full";
			let res: BridgeExecBashResult;
			try {
				res = await bridge.execBash(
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
			} catch (err) {
				if (execOptions.signal?.aborted) {
					throw new Error("aborted");
				}
				throw err;
			}

			for (const warning of collectWarnings(res)) {
				execOptions.onData(Buffer.from(`\n[pi-modal] ${warning}\n`, "utf-8"));
			}

			if (res.cancelled || execOptions.signal?.aborted) {
				throw new Error("aborted");
			}
			if (res.timedOut) {
				throw new Error(`timeout:${execOptions.timeout ?? ""}`);
			}

			return { exitCode: typeof res.exitCode === "number" ? res.exitCode : 1 };
		},
	};
}

export function createModalReadOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
	signal?: AbortSignal,
): ReadOperations {
	return {
		readFile: async (absolutePath) => {
			const res = await bridge.fsOp<{ contentB64?: string }>(
				{
					op: "read",
					path: toGuestPath(localCwd, absolutePath),
				},
				{ signal },
			);
			return Buffer.from(res.contentB64 ?? "", "base64");
		},
		access: async (absolutePath) => {
			await bridge.fsOp(
				{
					op: "access",
					path: toGuestPath(localCwd, absolutePath),
					mode: "r",
				},
				{ signal },
			);
		},
		detectImageMimeType: async (absolutePath) => {
			const res = await bridge.fsOp<{ mimeType?: string | null }>(
				{
					op: "detect_mime",
					path: toGuestPath(localCwd, absolutePath),
				},
				{ signal },
			);
			return res.mimeType ?? null;
		},
	};
}

export function createModalWriteOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
	signal?: AbortSignal,
): WriteOperations {
	return {
		writeFile: async (absolutePath, content) => {
			await bridge.fsOp(
				{
					op: "write",
					path: toGuestPath(localCwd, absolutePath),
					contentB64: Buffer.from(content, "utf-8").toString("base64"),
				},
				{ signal },
			);
		},
		mkdir: async (dir) => {
			await bridge.fsOp(
				{
					op: "mkdir",
					path: toGuestPath(localCwd, dir),
				},
				{ signal },
			);
		},
	};
}

export function createModalEditOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
	signal?: AbortSignal,
): EditOperations {
	return {
		readFile: async (absolutePath) => {
			const res = await bridge.fsOp<{ contentB64?: string }>(
				{
					op: "read",
					path: toGuestPath(localCwd, absolutePath),
				},
				{ signal },
			);
			return Buffer.from(res.contentB64 ?? "", "base64");
		},
		writeFile: async (absolutePath, content) => {
			await bridge.fsOp(
				{
					op: "write",
					path: toGuestPath(localCwd, absolutePath),
					contentB64: Buffer.from(content, "utf-8").toString("base64"),
				},
				{ signal },
			);
		},
		access: async (absolutePath) => {
			await bridge.fsOp(
				{
					op: "access",
					path: toGuestPath(localCwd, absolutePath),
					mode: "rw",
				},
				{ signal },
			);
		},
	};
}

export function createModalLsOperations(
	bridge: ModalBridgeClient,
	localCwd: string,
	signal?: AbortSignal,
): LsOperations {
	return {
		exists: async (absolutePath) => {
			const res = await bridge.fsOp<BridgeFsStatResult>(
				{
					op: "stat",
					path: toGuestPath(localCwd, absolutePath),
				},
				{ signal },
			);
			return Boolean(res.exists);
		},
		stat: async (absolutePath) => {
			const guestPath = toGuestPath(localCwd, absolutePath);
			const res = await bridge.fsOp<BridgeFsStatResult>(
				{
					op: "stat",
					path: guestPath,
				},
				{ signal },
			);
			if (!res.exists) {
				throw new Error(`ENOENT: no such file or directory, stat '${guestPath}'`);
			}
			return { isDirectory: () => Boolean(res.isDirectory) };
		},
		readdir: async (absolutePath) => {
			const guestPath = toGuestPath(localCwd, absolutePath);
			const res = await bridge.fsOp<BridgeFsLsResult>(
				{
					op: "ls",
					path: guestPath,
				},
				{ signal },
			);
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
	signal?: AbortSignal,
): FindOperations {
	return {
		exists: async (absolutePath) => {
			const res = await bridge.fsOp<BridgeFsStatResult>(
				{
					op: "stat",
					path: toGuestPath(localCwd, absolutePath),
				},
				{ signal },
			);
			return Boolean(res.exists);
		},
		glob: async (pattern, searchCwd, options) => {
			const res = await bridge.fsOp<{ results?: string[] }>(
				{
					op: "find",
					pattern,
					searchPath: toGuestPath(localCwd, searchCwd),
					ignore: options.ignore,
					limit: options.limit,
				},
				{ signal },
			);
			return Array.isArray(res.results) ? res.results : [];
		},
	};
}

interface LocalToolDefinitions {
	read: ReturnType<typeof createReadToolDefinition>;
	write: ReturnType<typeof createWriteToolDefinition>;
	edit: ReturnType<typeof createEditToolDefinition>;
	bash: ReturnType<typeof createBashToolDefinition>;
	ls: ReturnType<typeof createLsToolDefinition>;
	find: ReturnType<typeof createFindToolDefinition>;
	grep: ReturnType<typeof createGrepToolDefinition>;
}

export function registerModalTools(pi: ExtensionAPI, runtime: ModalToolRuntime): void {
	const localToolCache = new Map<string, LocalToolDefinitions>();

	const getLocalTools = (cwd: string): LocalToolDefinitions => {
		const cached = localToolCache.get(cwd);
		if (cached) {
			localToolCache.delete(cwd);
			localToolCache.set(cwd, cached);
			return cached;
		}
		const created: LocalToolDefinitions = {
			read: createReadToolDefinition(cwd),
			write: createWriteToolDefinition(cwd),
			edit: createEditToolDefinition(cwd),
			bash: createBashToolDefinition(cwd),
			ls: createLsToolDefinition(cwd),
			find: createFindToolDefinition(cwd),
			grep: createGrepToolDefinition(cwd),
		};
		if (localToolCache.size >= MAX_LOCAL_TOOL_CACHE_ENTRIES) {
			const oldest = localToolCache.keys().next().value;
			if (oldest !== undefined) {
				localToolCache.delete(oldest);
			}
		}
		localToolCache.set(cwd, created);
		return created;
	};

	const initCwd = process.cwd();
	const baseTools = getLocalTools(initCwd);

	pi.registerTool({
		...baseTools.read,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).read.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			throwIfAborted(signal);
			await runtime.ensureBridgeReady(localCwd);
			throwIfAborted(signal);

			const guestPath = toGuestPath(localCwd, params.path);
			const ops = createModalReadOperations(runtime.getBridge(), localCwd, signal);
			await ops.access(guestPath);
			throwIfAborted(signal);

			const mimeType = ops.detectImageMimeType ? await ops.detectImageMimeType(guestPath) : null;
			throwIfAborted(signal);

			if (mimeType) {
				// Delegate image reads to Pi's read tool so image resizing/hints/model checks match Pi.
				const remoteImageRead = createReadToolDefinition(GUEST_WORKSPACE, {
					operations: {
						access: async () => {},
						detectImageMimeType: async () => mimeType,
						readFile: () => ops.readFile(guestPath),
					},
				});
				return remoteImageRead.execute(
					toolCallId,
					{ ...params, path: guestPath },
					signal,
					onUpdate,
					{ ...ctx, cwd: GUEST_WORKSPACE },
				);
			}

			// Text reads bypass Pi's local host `resolveReadPathAsync` fs.access probing completely.
			const buffer = await ops.readFile(guestPath);
			throwIfAborted(signal);

			const allLines = buffer.toString("utf-8").split("\n");
			const totalFileLines = allLines.length;
			const startLine = params.offset ? Math.max(0, params.offset - 1) : 0;
			const startLineDisplay = startLine + 1;

			if (startLine >= totalFileLines) {
				throw new Error(
					`Offset ${params.offset} is beyond end of file (${totalFileLines} lines total)`,
				);
			}

			const endLine =
				params.limit === undefined ? undefined : Math.min(startLine + params.limit, totalFileLines);
			const selectedContent = allLines.slice(startLine, endLine).join("\n");
			const truncation = truncateHead(selectedContent);
			const firstLineBytes = truncation.firstLineExceedsLimit
				? Buffer.byteLength(allLines[startLine] ?? "", "utf-8")
				: 0;
			const userLimitedLines =
				params.limit === undefined
					? undefined
					: Math.min(startLine + params.limit, totalFileLines) - startLine;

			let outputText: string;
			let details: ReadToolDetails | undefined;

			if (truncation.firstLineExceedsLimit) {
				const firstLineSize = formatSize(firstLineBytes);
				outputText = `[Line ${startLineDisplay} is ${firstLineSize}, exceeds ${formatSize(DEFAULT_MAX_BYTES)} limit. Use bash: sed -n '${startLineDisplay}p' ${params.path} | head -c ${DEFAULT_MAX_BYTES}]`;
				details = { truncation };
			} else if (truncation.truncated) {
				const endLineDisplay = startLineDisplay + truncation.outputLines - 1;
				const nextOffset = endLineDisplay + 1;
				outputText = truncation.content;
				if (truncation.truncatedBy === "lines") {
					outputText += `\n\n[Showing lines ${startLineDisplay}-${endLineDisplay} of ${totalFileLines}. Use offset=${nextOffset} to continue.]`;
				} else {
					outputText += `\n\n[Showing lines ${startLineDisplay}-${endLineDisplay} of ${totalFileLines} (${formatSize(DEFAULT_MAX_BYTES)} limit). Use offset=${nextOffset} to continue.]`;
				}
				details = { truncation };
			} else if (userLimitedLines !== undefined && startLine + userLimitedLines < totalFileLines) {
				const remaining = totalFileLines - (startLine + userLimitedLines);
				const nextOffset = startLine + userLimitedLines + 1;
				outputText = `${truncation.content}\n\n[${remaining} more lines in file. Use offset=${nextOffset} to continue.]`;
			} else {
				outputText = truncation.content;
			}

			return {
				content: [{ type: "text", text: outputText }],
				details,
			};
		},
	});

	pi.registerTool({
		...baseTools.write,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).write.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteWrite = createWriteToolDefinition(GUEST_WORKSPACE, {
				operations: createModalWriteOperations(runtime.getBridge(), localCwd, signal),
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
		...baseTools.edit,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).edit.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteEdit = createEditToolDefinition(GUEST_WORKSPACE, {
				operations: createModalEditOperations(runtime.getBridge(), localCwd, signal),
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
		...baseTools.bash,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			const mode = runtime.getMode();
			const cfg = runtime.getConfig();
			const decision = resolveBashRouting(params.command, mode, cfg, {
				allowLocalDirective: Boolean(cfg.allowLlmLocalDirective),
			});

			if (decision.target === "local") {
				return getLocalTools(localCwd).bash.execute(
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
		...baseTools.ls,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).ls.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			throwIfAborted(signal);
			await runtime.ensureBridgeReady(localCwd);
			throwIfAborted(signal);

			const guestPath = toGuestPath(localCwd, params.path ?? ".");
			const effectiveLimit = Math.max(1, Math.floor(params.limit ?? DEFAULT_LS_LIMIT));
			const bridge = runtime.getBridge();
			const res = await bridge.fsOp<BridgeFsLsResult>(
				{
					op: "ls",
					path: guestPath,
				},
				{ signal },
			);
			throwIfAborted(signal);

			if (!res.exists) {
				throw new Error(`Path not found: ${guestPath}`);
			}
			if (!res.isDirectory) {
				throw new Error(`Not a directory: ${guestPath}`);
			}

			const entries = Array.isArray(res.entries) ? [...res.entries] : [];
			entries.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));

			const entryTypes =
				res.entryTypes && typeof res.entryTypes === "object" ? res.entryTypes : undefined;
			const results: string[] = [];
			let entryLimitReached = false;

			for (const entry of entries) {
				if (results.length >= effectiveLimit) {
					entryLimitReached = true;
					break;
				}
				let isDir = false;
				if (entryTypes) {
					isDir = entryTypes[entry] === "dir";
				} else {
					try {
						const st = await bridge.fsOp<BridgeFsStatResult>(
							{
								op: "stat",
								path: path.posix.join(guestPath, entry),
							},
							{ signal },
						);
						if (!st.exists) continue;
						isDir = Boolean(st.isDirectory);
					} catch {
						throwIfAborted(signal);
						continue;
					}
				}
				results.push(isDir ? `${entry}/` : entry);
			}
			throwIfAborted(signal);

			if (results.length === 0) {
				return {
					content: [{ type: "text", text: "(empty directory)" }],
					details: undefined,
				};
			}

			const truncation = truncateHead(results.join("\n"), { maxLines: Number.MAX_SAFE_INTEGER });
			let output = truncation.content;
			const details: LsToolDetails = {};
			const notices: string[] = [];

			if (entryLimitReached) {
				notices.push(
					`${effectiveLimit} entries limit reached. Use limit=${effectiveLimit * 2} for more`,
				);
				details.entryLimitReached = effectiveLimit;
			}
			if (truncation.truncated) {
				notices.push(`${formatSize(DEFAULT_MAX_BYTES)} limit reached`);
				details.truncation = truncation;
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

	pi.registerTool({
		...baseTools.find,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).find.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			await runtime.ensureBridgeReady(localCwd);
			const remoteFind = createFindToolDefinition(GUEST_WORKSPACE, {
				operations: createModalFindOperations(runtime.getBridge(), localCwd, signal),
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
		...baseTools.grep,
		async execute(toolCallId, params, signal, onUpdate, ctx) {
			const localCwd = runtime.getCwd(ctx.cwd);
			if (runtime.getMode() !== "full") {
				return getLocalTools(localCwd).grep.execute(toolCallId, params, signal, onUpdate, ctx);
			}
			throwIfAborted(signal);
			await runtime.ensureBridgeReady(localCwd);
			throwIfAborted(signal);

			const limit = Math.max(1, params.limit ?? 100);
			const res = await runtime.getBridge().fsOp<{
				lines?: string[];
				matchLimitReached?: boolean;
				linesTruncated?: boolean;
			}>(
				{
					op: "grep",
					pattern: params.pattern,
					searchPath: toGuestPath(localCwd, params.path ?? "."),
					glob: params.glob,
					ignoreCase: Boolean(params.ignoreCase),
					literal: Boolean(params.literal),
					context: params.context ?? 0,
					limit,
				},
				{ signal },
			);
			throwIfAborted(signal);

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
