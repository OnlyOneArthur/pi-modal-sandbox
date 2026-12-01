import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import {
	HOST_FS_ONLY_TOOLS,
	type LoadedModalConfig,
	type ModalConfig,
	type ModalConfigOverrides,
	type ModalImageConfig,
	type ModalMode,
} from "./types.ts";

export const DEFAULT_LOCAL_COMMAND_PREFIXES: readonly string[] = [
	"git push",
	"git pull",
	"git fetch",
	"git remote",
	"gh ",
	"ssh ",
	"scp ",
	"rsync ",
	"sudo ",
	"systemctl ",
	"journalctl ",
	"docker ",
	"podman ",
	"xdg-open ",
	"agent-browser",
	"modal ",
];

export const PROJECT_RESTRICTED_KEYS = [
	"allowHomeDirSync",
	"syncDotEnv",
	"defaultMode",
	"localCommandPrefixes",
	"localCommandRegexes",
	"trustedProjects",
	"hostOnlyTools",
	"allowLlmLocalDirective",
] as const;

export const PROJECT_PRIVILEGED_KEYS = [
	"volumes",
	"ports",
	"workerModel",
	"image",
	"gpu",
	"cpu",
	"memoryMb",
	"sandboxTimeoutSec",
	"idleTimeoutSec",
	"maxArchiveMb",
] as const;

export const CONFIG_BOUNDS = {
	cpu: { min: 0.125, max: 64 },
	memoryMb: { min: 128, max: 335872 },
	sandboxTimeoutSec: { min: 60, max: 86400 },
	idleTimeoutSec: { min: 0, max: 86400 },
	maxArchiveMb: { min: 1, max: 2048 },
} as const;

const KNOWN_MODAL_GPU_BASES = new Set<string>([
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
]);

const VOLUME_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const GPU_SPEC_RE = /^([A-Za-z0-9-]+)(?::([1-8]))?$/;

export interface LoadModalConfigOptions {
	trustedProject?: boolean;
}

export const DEFAULT_MODAL_CONFIG: Readonly<ModalConfig> = {
	defaultMode: "off",
	cpu: 4,
	memoryMb: 8192,
	gpu: null,
	sandboxTimeoutSec: 3600,
	idleTimeoutSec: 600,
	maxArchiveMb: 100,
	syncDotEnv: false,
	allowHomeDirSync: false,
	widget: true,
	ports: [],
	volumes: {},
	workerModel: null,
	image: {
		apt: [],
		pip: [],
		npm: [],
		commands: [],
		env: {},
	},
	localCommandPrefixes: [...DEFAULT_LOCAL_COMMAND_PREFIXES],
	localCommandRegexes: [],
	trustedProjects: [],
	hostOnlyTools: [...HOST_FS_ONLY_TOOLS],
	allowLlmLocalDirective: false,
};

export function resolvePiAgentDir(env: NodeJS.ProcessEnv = process.env): string {
	const raw = env.PI_CODING_AGENT_DIR?.trim();
	if (raw) return path.resolve(raw);
	return path.join(os.homedir(), ".pi", "agent");
}

export function resolvePackageRoot(): string {
	return path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
}

export function cloneConfig(cfg: ModalConfig): ModalConfig {
	return {
		...cfg,
		ports: [...cfg.ports],
		volumes: { ...cfg.volumes },
		image: {
			apt: [...cfg.image.apt],
			pip: [...cfg.image.pip],
			npm: [...cfg.image.npm],
			commands: [...cfg.image.commands],
			env: { ...cfg.image.env },
			...(cfg.image.piVersion ? { piVersion: cfg.image.piVersion } : {}),
		},
		localCommandPrefixes: [...cfg.localCommandPrefixes],
		localCommandRegexes: [...cfg.localCommandRegexes],
		trustedProjects: [...cfg.trustedProjects],
		hostOnlyTools: [...cfg.hostOnlyTools],
	};
}

export function normalizeMode(value: unknown, fallback: ModalMode = "off"): ModalMode {
	if (typeof value !== "string") return fallback;
	const lowered = value.trim().toLowerCase();
	if (lowered === "off" || lowered === "bash" || lowered === "full") {
		return lowered;
	}
	return fallback;
}

export function isValidGpuSpec(gpu: string): boolean {
	if (typeof gpu !== "string") return false;
	const trimmed = gpu.trim();
	if (!trimmed) return false;
	const lowered = trimmed.toLowerCase();
	if (lowered === "off" || lowered === "none" || lowered === "null") {
		return true;
	}
	const match = GPU_SPEC_RE.exec(trimmed);
	if (!match) return false;
	const base = (match[1] ?? "").toUpperCase();
	return KNOWN_MODAL_GPU_BASES.has(base);
}

export function normalizeGpu(value: unknown): string | null {
	if (value === null || value === undefined) return null;
	if (typeof value !== "string") return null;
	const trimmed = value.trim();
	if (!trimmed) return null;
	const lowered = trimmed.toLowerCase();
	if (lowered === "off" || lowered === "none" || lowered === "null") return null;
	return trimmed;
}

export function normalizePorts(value: unknown): number[] {
	if (!Array.isArray(value)) return [];
	const seen = new Set<number>();
	for (const item of value) {
		const num = typeof item === "number" ? item : Number(item);
		if (Number.isInteger(num) && num >= 1 && num <= 65535) {
			seen.add(num);
		}
	}
	return [...seen].sort((a, b) => a - b);
}

export function normalizeMountPath(mountPath: string): string {
	const trimmed = mountPath.trim();
	if (!trimmed) return "";
	const normalized = path.posix.normalize(trimmed);
	if (normalized.length > 1) {
		return normalized.replace(/\/+$/, "") || "/";
	}
	return normalized;
}

export function isValidVolumeName(name: string): boolean {
	return typeof name === "string" && VOLUME_NAME_RE.test(name);
}

export function isValidMountPath(mountPath: string): boolean {
	const trimmed = mountPath.trim();
	if (!trimmed.startsWith("/")) return false;
	const normalized = normalizeMountPath(trimmed);
	if (normalized === "/" || normalized === "/workspace" || normalized.startsWith("/workspace/")) {
		return false;
	}
	if (normalized === "/tmp" || normalized.startsWith("/tmp/pi-")) {
		return false;
	}
	return true;
}

export function normalizeVolumes(value: unknown): Record<string, string> {
	if (!value || typeof value !== "object" || Array.isArray(value)) return {};
	const out: Record<string, string> = {};
	for (const [rawKey, rawVal] of Object.entries(value as Record<string, unknown>)) {
		if (typeof rawVal !== "string") continue;
		const k = rawKey.trim();
		const v = rawVal.trim();
		if (!k || !v) continue;
		const kIsPath = k.startsWith("/");
		const vIsPath = v.startsWith("/");
		if (kIsPath === vIsPath) continue;
		const rawMountPath = kIsPath ? k : v;
		const volumeName = kIsPath ? v : k;
		const mountPath = normalizeMountPath(rawMountPath);
		if (!isValidMountPath(mountPath) || !isValidVolumeName(volumeName)) continue;
		out[mountPath] = volumeName;
	}
	return out;
}

function isInRange(value: unknown, min: number, max: number): value is number {
	return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max;
}

function normalizeStringArray(value: unknown): string[] | undefined {
	if (!Array.isArray(value)) return undefined;
	return value
		.filter((item): item is string => typeof item === "string")
		.map((item) => item.trim())
		.filter((item) => item.length > 0);
}

function normalizeStringRecord(value: unknown): Record<string, string> | undefined {
	if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
	const out: Record<string, string> = {};
	for (const [key, val] of Object.entries(value as Record<string, unknown>)) {
		const trimmedKey = key.trim();
		if (!trimmedKey || typeof val !== "string") continue;
		out[trimmedKey] = val;
	}
	return out;
}

function mergeImageConfig(base: ModalImageConfig, raw: unknown): ModalImageConfig {
	if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
		return {
			apt: [...base.apt],
			pip: [...base.pip],
			npm: [...base.npm],
			commands: [...base.commands],
			env: { ...base.env },
			...(base.piVersion ? { piVersion: base.piVersion } : {}),
		};
	}
	const obj = raw as Record<string, unknown>;
	const apt = normalizeStringArray(obj.apt) ?? [...base.apt];
	const pip = normalizeStringArray(obj.pip) ?? [...base.pip];
	const npm = normalizeStringArray(obj.npm) ?? [...base.npm];
	const commands = normalizeStringArray(obj.commands) ?? [...base.commands];
	const envPatch = normalizeStringRecord(obj.env);
	const piVersion =
		typeof obj.piVersion === "string" && obj.piVersion.trim()
			? obj.piVersion.trim()
			: base.piVersion;
	return {
		apt,
		pip,
		npm,
		commands,
		env: envPatch ? { ...base.env, ...envPatch } : { ...base.env },
		...(piVersion ? { piVersion } : {}),
	};
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
	return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function expandTildePath(rawPath: string): string {
	if (rawPath === "~") return os.homedir();
	if (rawPath.startsWith("~/") || rawPath.startsWith("~\\")) {
		return path.join(os.homedir(), rawPath.slice(2));
	}
	return rawPath;
}

function readJsonObject(filePath: string): {
	loaded: boolean;
	data: Record<string, unknown> | null;
	warning?: string;
} {
	if (!fs.existsSync(filePath)) {
		return { loaded: false, data: null };
	}
	try {
		const raw = fs.readFileSync(filePath, "utf-8");
		const parsed: unknown = JSON.parse(raw);
		if (!isPlainObject(parsed)) {
			return {
				loaded: false,
				data: null,
				warning: `Ignored malformed config at ${filePath}: expected a JSON object.`,
			};
		}
		return { loaded: true, data: parsed };
	} catch (err) {
		const message = err instanceof Error ? err.message : String(err);
		return {
			loaded: false,
			data: null,
			warning: `Failed to parse config at ${filePath}: ${message}`,
		};
	}
}

function applyRawConfig(
	target: ModalConfig,
	raw: Record<string, unknown>,
	allowRestrictedSecurityKeys: boolean,
): void {
	if (isInRange(raw.cpu, CONFIG_BOUNDS.cpu.min, CONFIG_BOUNDS.cpu.max)) {
		target.cpu = raw.cpu;
	}
	if (isInRange(raw.memoryMb, CONFIG_BOUNDS.memoryMb.min, CONFIG_BOUNDS.memoryMb.max)) {
		target.memoryMb = Math.round(raw.memoryMb);
	}
	if ("gpu" in raw) {
		target.gpu = normalizeGpu(raw.gpu);
	}
	if (
		isInRange(
			raw.sandboxTimeoutSec,
			CONFIG_BOUNDS.sandboxTimeoutSec.min,
			CONFIG_BOUNDS.sandboxTimeoutSec.max,
		)
	) {
		target.sandboxTimeoutSec = Math.round(raw.sandboxTimeoutSec);
	}
	if (
		isInRange(
			raw.idleTimeoutSec,
			CONFIG_BOUNDS.idleTimeoutSec.min,
			CONFIG_BOUNDS.idleTimeoutSec.max,
		)
	) {
		target.idleTimeoutSec = Math.round(raw.idleTimeoutSec);
	}
	if (isInRange(raw.maxArchiveMb, CONFIG_BOUNDS.maxArchiveMb.min, CONFIG_BOUNDS.maxArchiveMb.max)) {
		target.maxArchiveMb = Math.round(raw.maxArchiveMb);
	}
	if (typeof raw.widget === "boolean") {
		target.widget = raw.widget;
	}
	if (raw.ports !== undefined) {
		target.ports = normalizePorts(raw.ports);
	}
	if (raw.volumes !== undefined && isPlainObject(raw.volumes)) {
		target.volumes = {
			...target.volumes,
			...normalizeVolumes(raw.volumes),
		};
	}
	if ("workerModel" in raw) {
		if (raw.workerModel === null || raw.workerModel === "") {
			target.workerModel = null;
		} else if (typeof raw.workerModel === "string" && raw.workerModel.trim()) {
			target.workerModel = raw.workerModel.trim();
		}
	}
	if (raw.image !== undefined) {
		target.image = mergeImageConfig(target.image, raw.image);
	}

	if (allowRestrictedSecurityKeys) {
		if (raw.defaultMode !== undefined) {
			target.defaultMode = normalizeMode(raw.defaultMode, target.defaultMode);
		}
		if (Array.isArray(raw.localCommandPrefixes)) {
			target.localCommandPrefixes = raw.localCommandPrefixes.filter(
				(item): item is string => typeof item === "string" && item.length > 0,
			);
		}
		if (Array.isArray(raw.localCommandRegexes)) {
			target.localCommandRegexes = raw.localCommandRegexes.filter(
				(item): item is string => typeof item === "string" && item.length > 0,
			);
		}
		if (typeof raw.syncDotEnv === "boolean") {
			target.syncDotEnv = raw.syncDotEnv;
		}
		if (typeof raw.allowHomeDirSync === "boolean") {
			target.allowHomeDirSync = raw.allowHomeDirSync;
		}
		if (Array.isArray(raw.trustedProjects)) {
			target.trustedProjects = normalizeStringArray(raw.trustedProjects) ?? [];
		}
		if (Array.isArray(raw.hostOnlyTools)) {
			target.hostOnlyTools = normalizeStringArray(raw.hostOnlyTools) ?? [];
		}
		if (typeof raw.allowLlmLocalDirective === "boolean") {
			target.allowLlmLocalDirective = raw.allowLlmLocalDirective;
		}
	}
}

export function loadModalConfig(
	cwd: string,
	env: NodeJS.ProcessEnv = process.env,
	sessionOverrides?: ModalConfigOverrides,
	options?: LoadModalConfigOptions,
): LoadedModalConfig {
	const config = cloneConfig(DEFAULT_MODAL_CONFIG);
	const resolvedCwd = path.resolve(cwd);
	const agentDir = resolvePiAgentDir(env);
	const globalConfigPath = path.join(agentDir, "modal-backend.json");
	const projectConfigPath = path.join(resolvedCwd, ".pi", "modal.json");
	const trustWarnings: string[] = [];
	const envOverrides: string[] = [];
	const untrustedProjectKeys: string[] = [];

	// 1. Global personal config (<agentDir>/modal-backend.json) — trusted scope
	const globalRead = readJsonObject(globalConfigPath);
	if (globalRead.warning) trustWarnings.push(globalRead.warning);
	if (globalRead.data) {
		applyRawConfig(config, globalRead.data, true);
	}

	const isInTrustedProjects = config.trustedProjects.some(
		(entry) => path.resolve(expandTildePath(entry)) === resolvedCwd,
	);
	const projectTrusted =
		options?.trustedProject === true ||
		env.PI_MODAL_TRUST_PROJECT?.trim() === "1" ||
		isInTrustedProjects;

	// 2. Project config (<cwd>/.pi/modal.json) — repo scope gated by trust boundary
	const projectRead = readJsonObject(projectConfigPath);
	if (projectRead.warning) trustWarnings.push(projectRead.warning);
	if (projectRead.data) {
		const sanitized: Record<string, unknown> = { ...projectRead.data };
		for (const restrictedKey of PROJECT_RESTRICTED_KEYS) {
			if (restrictedKey in sanitized) {
				delete sanitized[restrictedKey];
				trustWarnings.push(
					`Security trust boundary: ignored "${restrictedKey}" in project config (${projectConfigPath}); configure it only in personal ${globalConfigPath}.`,
				);
			}
		}
		if (!projectTrusted) {
			for (const privilegedKey of PROJECT_PRIVILEGED_KEYS) {
				if (privilegedKey in sanitized) {
					delete sanitized[privilegedKey];
					untrustedProjectKeys.push(privilegedKey);
				}
			}
			if (untrustedProjectKeys.length > 0) {
				trustWarnings.push(
					`Untrusted project config (${projectConfigPath}): ignored ${untrustedProjectKeys.join(", ")}. Run /modal trust or add "${resolvedCwd}" to trustedProjects in ${globalConfigPath} to enable them.`,
				);
			}
		}
		applyRawConfig(config, sanitized, false);
	}

	// 3. Environment variable overrides
	if (env.PI_MODAL_MODE?.trim()) {
		const parsedMode = normalizeMode(env.PI_MODAL_MODE, config.defaultMode);
		if (parsedMode === env.PI_MODAL_MODE.trim().toLowerCase()) {
			config.defaultMode = parsedMode;
			envOverrides.push(`PI_MODAL_MODE=${parsedMode}`);
		}
	}
	if (env.PI_MODAL_CPU?.trim()) {
		const parsedCpu = Number(env.PI_MODAL_CPU.trim());
		if (isInRange(parsedCpu, CONFIG_BOUNDS.cpu.min, CONFIG_BOUNDS.cpu.max)) {
			config.cpu = parsedCpu;
			envOverrides.push(`PI_MODAL_CPU=${parsedCpu}`);
		}
	}
	if (env.PI_MODAL_MEMORY_MB?.trim()) {
		const parsedMem = Number(env.PI_MODAL_MEMORY_MB.trim());
		if (isInRange(parsedMem, CONFIG_BOUNDS.memoryMb.min, CONFIG_BOUNDS.memoryMb.max)) {
			config.memoryMb = Math.round(parsedMem);
			envOverrides.push(`PI_MODAL_MEMORY_MB=${config.memoryMb}`);
		}
	}
	if (env.PI_MODAL_GPU !== undefined && env.PI_MODAL_GPU.trim().length > 0) {
		config.gpu = normalizeGpu(env.PI_MODAL_GPU);
		envOverrides.push(`PI_MODAL_GPU=${config.gpu ?? "off"}`);
	}

	// 4. Live session overrides (/modal scale, gpu, tunnel, volume, widget)
	if (sessionOverrides) {
		if (isInRange(sessionOverrides.cpu, CONFIG_BOUNDS.cpu.min, CONFIG_BOUNDS.cpu.max)) {
			config.cpu = sessionOverrides.cpu;
		}
		if (
			isInRange(sessionOverrides.memoryMb, CONFIG_BOUNDS.memoryMb.min, CONFIG_BOUNDS.memoryMb.max)
		) {
			config.memoryMb = Math.round(sessionOverrides.memoryMb);
		}
		if ("gpu" in sessionOverrides && sessionOverrides.gpu !== undefined) {
			config.gpu = normalizeGpu(sessionOverrides.gpu);
		}
		if (sessionOverrides.sandboxTimeoutSec !== undefined) config.sandboxTimeoutSec = sessionOverrides.sandboxTimeoutSec;
		if (sessionOverrides.ports !== undefined) {
			config.ports = normalizePorts(sessionOverrides.ports);
		}
		if (sessionOverrides.volumes !== undefined) {
			config.volumes = normalizeVolumes(sessionOverrides.volumes);
		}
		if (typeof sessionOverrides.widget === "boolean") {
			config.widget = sessionOverrides.widget;
		}
		if (sessionOverrides.image !== undefined) {
			config.image = mergeImageConfig(config.image, sessionOverrides.image);
		}
	}

	return {
		config,
		agentDir,
		globalConfigPath,
		globalConfigLoaded: globalRead.loaded,
		projectConfigPath,
		projectConfigLoaded: projectRead.loaded,
		projectTrusted,
		untrustedProjectKeys,
		trustWarnings,
		envOverrides,
	};
}
