import * as fs from "node:fs";
import * as path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { resolvePackageRoot, resolvePiAgentDir } from "./config.ts";
import type { SubagentRegistrationResult } from "./types.ts";

export const RUNTIME_AGENT_REGISTER_EVENT = "pi-subagents:runtime-agent-register:v1";
export const RUNTIME_AGENT_REGISTER_VERSION = 1;
export const MODAL_WORKER_AGENT_NAME = "modal-worker";
export const MODAL_WORKER_DEFAULT_TIMEOUT_MS = 1_800_000;

export const MODAL_WORKER_DESCRIPTION =
	"Isolated headless Pi coding worker running inside an ephemeral Modal cloud sandbox (auto-syncs workspace out and diffs back cleanly)";

export const MODAL_WORKER_SYSTEM_PROMPT = [
	"You are a focused implementation worker executing inside an isolated Modal cloud Linux sandbox.",
	"",
	"Operating rules:",
	"- Your current working directory is /workspace, which is a clean snapshot of the caller's repository (credential files are filtered according to your Modal config).",
	"- Read, edit, write, build, and test freely inside /workspace.",
	"- All modified, created, and deleted files under /workspace will be automatically synced back to the caller's local machine when you exit — leave the workspace clean (no stray temporary artifacts).",
	"- Never attempt to access local host services (localhost on the user's machine is unreachable from Modal).",
	"- Report concisely: summary of changes, exact files modified, and test/build verification output.",
].join("\n");

export interface RuntimeAgentRegistrationHandle {
	dispose(): void;
}

export interface RuntimeAgentRegisterRequest {
	version: number;
	name: string;
	definition: {
		description: string;
		systemPrompt: string;
		systemPromptMode: "replace";
		inheritProjectContext: boolean;
		inheritSkills: boolean;
		defaultAsync: boolean;
		defaultTimeoutMs: number;
		runner: {
			type: "external-cli";
			command: string;
			promptDelivery: "stdin";
		};
	};
	result?:
		| { ok: true; registration: RuntimeAgentRegistrationHandle }
		| { ok: false; error: unknown };
}

export function findExistingModalWorkerFile(
	cwd: string,
	env: NodeJS.ProcessEnv = process.env,
): string | null {
	const agentDir = resolvePiAgentDir(env);
	const candidates = [
		path.join(agentDir, "agents", `${MODAL_WORKER_AGENT_NAME}.md`),
		path.join(path.resolve(cwd), ".pi", "agents", `${MODAL_WORKER_AGENT_NAME}.md`),
	];
	for (const candidate of candidates) {
		if (fs.existsSync(candidate)) {
			return candidate;
		}
	}
	return null;
}

export function registerModalSubagentIfSafe(
	pi: Pick<ExtensionAPI, "events">,
	cwd: string,
	env: NodeJS.ProcessEnv = process.env,
	packageRoot: string = resolvePackageRoot(),
): SubagentRegistrationResult {
	const existingPath = findExistingModalWorkerFile(cwd, env);
	if (existingPath) {
		return {
			status: "skipped-file-exists",
			path: existingPath,
		};
	}

	const workerCommand = path.join(packageRoot, "bin", "pi-modal-worker");
	const request: RuntimeAgentRegisterRequest = {
		version: RUNTIME_AGENT_REGISTER_VERSION,
		name: MODAL_WORKER_AGENT_NAME,
		definition: {
			description: MODAL_WORKER_DESCRIPTION,
			systemPrompt: MODAL_WORKER_SYSTEM_PROMPT,
			systemPromptMode: "replace",
			inheritProjectContext: true,
			inheritSkills: false,
			defaultAsync: true,
			defaultTimeoutMs: MODAL_WORKER_DEFAULT_TIMEOUT_MS,
			runner: {
				type: "external-cli",
				command: workerCommand,
				promptDelivery: "stdin",
			},
		},
	};

	try {
		pi.events.emit(RUNTIME_AGENT_REGISTER_EVENT, request);
	} catch (err) {
		const message = err instanceof Error ? err.message : String(err);
		return { status: "error", command: workerCommand, error: message };
	}

	const result = request.result;
	if (result === undefined) {
		return { status: "unavailable", command: workerCommand };
	}
	if (result.ok === true) {
		return {
			status: "registered",
			command: workerCommand,
			dispose:
				result.registration && typeof result.registration.dispose === "function"
					? () => result.registration.dispose()
					: undefined,
		};
	}
	const message = result.error instanceof Error ? result.error.message : String(result.error);
	return { status: "error", command: workerCommand, error: message };
}
