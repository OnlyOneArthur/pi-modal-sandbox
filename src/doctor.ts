import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { promisify } from "node:util";
import { resolvePackageRoot } from "./config.ts";
import { formatComputeSpec } from "./telemetry.ts";
import type {
	DoctorBridgeReport,
	LoadedModalConfig,
	SubagentRegistrationResult,
} from "./types.ts";

const execFileAsync = promisify(execFile);

export interface BridgeDoctorRunResult {
	report: DoctorBridgeReport | null;
	error?: string;
	exitCode: number;
}

function parseDoctorJson(raw: string): DoctorBridgeReport | null {
	const trimmed = raw.trim();
	if (!trimmed) return null;
	try {
		const parsed: unknown = JSON.parse(trimmed);
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
		const obj = parsed as Record<string, unknown>;
		if (typeof obj.ok !== "boolean") return null;
		return parsed as DoctorBridgeReport;
	} catch {
		return null;
	}
}

export async function runBridgeDoctorJson(
	packageRoot: string = resolvePackageRoot(),
	env: NodeJS.ProcessEnv = process.env,
	timeoutMs = 15_000,
): Promise<BridgeDoctorRunResult> {
	const bridgeBin = path.join(packageRoot, "bin", "pi-modal-bridge");
	if (!fs.existsSync(bridgeBin)) {
		return {
			report: null,
			error: `Bridge binary not found at ${bridgeBin}`,
			exitCode: 127,
		};
	}

	try {
		const { stdout } = await execFileAsync(
			bridgeBin,
			["--doctor", "--json", "--allow-unauthed"],
			{
				env,
				timeout: timeoutMs,
				maxBuffer: 1024 * 1024,
			},
		);
		const report = parseDoctorJson(stdout);
		if (!report) {
			return {
				report: null,
				error: `Bridge doctor returned non-JSON output: ${stdout.trim().slice(0, 200)}`,
				exitCode: 1,
			};
		}
		return { report, exitCode: 0 };
	} catch (err) {
		const execErr = err as { stdout?: string; stderr?: string; code?: number; message?: string };
		const fromStdout = typeof execErr.stdout === "string" ? parseDoctorJson(execErr.stdout) : null;
		if (fromStdout) {
			return {
				report: fromStdout,
				exitCode: typeof execErr.code === "number" ? execErr.code : 1,
			};
		}
		const detail = execErr.stderr?.trim() || execErr.message || String(err);
		return {
			report: null,
			error: detail,
			exitCode: typeof execErr.code === "number" ? execErr.code : 1,
		};
	}
}

function formatSubagentLine(subagentStatus: SubagentRegistrationResult): string {
	switch (subagentStatus.status) {
		case "registered":
			return `ok (runtime registered -> ${subagentStatus.command})`;
		case "skipped-file-exists":
			return `skipped (existing agent file takes precedence: ${subagentStatus.path})`;
		case "unavailable":
			return "not registered (pi-subagents not installed or listener inactive)";
		case "error":
			return `error (${subagentStatus.error})`;
	}
}

export function formatDoctorReport(input: {
	bridge: DoctorBridgeReport | null;
	bridgeError?: string;
	loadedConfig: LoadedModalConfig;
	subagentStatus: SubagentRegistrationResult;
	packageRoot: string;
}): string {
	const { bridge, bridgeError, loadedConfig, subagentStatus, packageRoot } = input;
	const { config } = loadedConfig;
	const lines: string[] = [];

	lines.push("pi-modal doctor");
	lines.push(`- packageRoot: ${packageRoot}`);

	if (bridge) {
		lines.push(`- python: ${bridge.python}`);
		lines.push(`- piVersion: ${bridge.piVersion}`);
		lines.push(
			`- modalSdk: ${bridge.modalSdk.ok ? `ok (${bridge.modalSdk.version ?? "installed"})` : `FAIL (${bridge.modalSdk.error ?? "not installed"})`}`,
		);
		lines.push(
			`- modalAuth: ${bridge.modalAuth.ok ? `ok (${bridge.modalAuth.source ?? "configured"})` : `missing (${bridge.modalAuth.error ?? "run modal token new"})`}`,
		);
		const cp = bridge.cloudProvider;
		const cpSummary = cp.ok
			? `ok (${cp.provider ?? "unknown"}${cp.model ? ` / ${cp.model}` : ""})`
			: `missing (${cp.warning ?? "no cloud LLM provider detected"})`;
		lines.push(`- cloudProvider: ${cpSummary}`);
		if (cp.availableProviders.length > 0) {
			lines.push(`  available: ${cp.availableProviders.join(", ")}`);
		}
		if (cp.ok && cp.warning) {
			lines.push(`  note: ${cp.warning}`);
		}
	} else {
		lines.push(`- bridge: FAIL (${bridgeError ?? "unknown error"})`);
	}

	const specStr = formatComputeSpec({
		cpu: config.cpu,
		memoryMb: config.memoryMb,
		gpu: config.gpu,
	});
	lines.push(
		`- config: mode=${config.defaultMode} spec=${specStr} idle=${config.idleTimeoutSec}s timeout=${config.sandboxTimeoutSec}s widget=${config.widget ? "on" : "off"}`,
	);
	lines.push(
		`  global: ${loadedConfig.globalConfigPath} (${loadedConfig.globalConfigLoaded ? "loaded" : "not present"})`,
	);
	lines.push(
		`  project: ${loadedConfig.projectConfigPath} (${loadedConfig.projectConfigLoaded ? "loaded" : "not present"})`,
	);
	if (config.ports.length > 0) {
		lines.push(`  ports: ${config.ports.join(", ")}`);
	}
	const volEntries = Object.entries(config.volumes);
	if (volEntries.length > 0) {
		lines.push(
			`  volumes: ${volEntries.map(([mount, name]) => `${name}:${mount}`).join(", ")}`,
		);
	}
	if (loadedConfig.envOverrides.length > 0) {
		lines.push(`  envOverrides: ${loadedConfig.envOverrides.join(", ")}`);
	}

	lines.push(`- modal-worker: ${formatSubagentLine(subagentStatus)}`);

	if (loadedConfig.trustWarnings.length > 0) {
		lines.push("- warnings:");
		for (const warning of loadedConfig.trustWarnings) {
			lines.push(`  ! ${warning}`);
		}
	}

	return lines.join("\n");
}

export async function runModalDoctor(options: {
	loadedConfig: LoadedModalConfig;
	subagentStatus: SubagentRegistrationResult;
	env?: NodeJS.ProcessEnv;
	packageRoot?: string;
}): Promise<{ ok: boolean; report: string; bridge: DoctorBridgeReport | null }> {
	const packageRoot = options.packageRoot ?? resolvePackageRoot();
	const run = await runBridgeDoctorJson(packageRoot, options.env ?? process.env);
	const report = formatDoctorReport({
		bridge: run.report,
		bridgeError: run.error,
		loadedConfig: options.loadedConfig,
		subagentStatus: options.subagentStatus,
		packageRoot,
	});
	const ok = Boolean(run.report?.ok);
	return { ok, report, bridge: run.report };
}
