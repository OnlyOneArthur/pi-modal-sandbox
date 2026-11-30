import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type {
	LoadedModalConfig,
	ModalConfig,
	ModalConfigOverrides,
	ModalImageConfig,
	ModalMode,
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

export const PROJECT_RESTRICTED_KEYS = ["allowHomeDirSync", "syncDotEnv", "localCommandPrefixes", "localCommandRegexes"] as const;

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

export function isValidMountPath(mountPath: string): boolean {
	if (!mountPath.startsWith("/")) return false;
	const normalized = path.posix.normalize(mountPath);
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
		const mountPath = kIsPath ? k : v;
		const volumeName = kIsPath ? v : k;
		if (!isValidMountPath(mountPath)) continue;
		out[path.posix.normalize(mountPath)] = volumeName;
	}
	return out;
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
	if (raw.defaultMode !== undefined) {
		target.defaultMode = normalizeMode(raw.defaultMode, target.defaultMode);
	}
	if (typeof raw.cpu === "number" && Number.isFinite(raw.cpu) && raw.cpu > 0) {
		target.cpu = raw.cpu;
	}
	if (typeof raw.memoryMb === "number" && Number.isFinite(raw.memoryMb) && raw.memoryMb > 0) {
		target.memoryMb = Math.round(raw.memoryMb);
	}
	if ("gpu" in raw) {
		target.gpu = normalizeGpu(raw.gpu);
	}
	if (
		typeof raw.sandboxTimeoutSec === "number" &&
		Number.isFinite(raw.sandboxTimeoutSec) &&
		raw.sandboxTimeoutSec > 0
	) {
		target.sandboxTimeoutSec = Math.round(raw.sandboxTimeoutSec);
	}
	if (
		typeof raw.idleTimeoutSec === "number" &&
		Number.isFinite(raw.idleTimeoutSec) &&
		raw.idleTimeoutSec >= 0
	) {
		target.idleTimeoutSec = Math.round(raw.idleTimeoutSec);
	}
	if (
		typeof raw.maxArchiveMb === "number" &&
		Number.isFinite(raw.maxArchiveMb) &&
		raw.maxArchiveMb > 0
	) {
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
	if (allowRestrictedSecurityKeys) {
		if (typeof raw.syncDotEnv === "boolean") {
			target.syncDotEnv = raw.syncDotEnv;
		}
		if (typeof raw.allowHomeDirSync === "boolean") {
			target.allowHomeDirSync = raw.allowHomeDirSync;
		}
	}
}

export function loadModalConfig(
	cwd: string,
	env: NodeJS.ProcessEnv = process.env,
	sessionOverrides?: ModalConfigOverrides,
): LoadedModalConfig {
	const config = cloneConfig(DEFAULT_MODAL_CONFIG);
	const agentDir = resolvePiAgentDir(env);
	const globalConfigPath = path.join(agentDir, "modal-backend.json");
	const projectConfigPath = path.join(path.resolve(cwd), ".pi", "modal.json");
	const trustWarnings: string[] = [];
	const envOverrides: string[] = [];

	// 1. Global personal config (<agentDir>/modal-backend.json) — trusted scope
	const globalRead = readJsonObject(globalConfigPath);
	if (globalRead.warning) trustWarnings.push(globalRead.warning);
	if (globalRead.data) {
		applyRawConfig(config, globalRead.data, true);
	}

	// 2. Project config (<cwd>/.pi/modal.json) — untrusted repo scope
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
		if (Number.isFinite(parsedCpu) && parsedCpu > 0) {
			config.cpu = parsedCpu;
			envOverrides.push(`PI_MODAL_CPU=${parsedCpu}`);
		}
	}
	if (env.PI_MODAL_MEMORY_MB?.trim()) {
		const parsedMem = Number(env.PI_MODAL_MEMORY_MB.trim());
		if (Number.isFinite(parsedMem) && parsedMem > 0) {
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
		if (
			typeof sessionOverrides.cpu === "number" &&
			Number.isFinite(sessionOverrides.cpu) &&
			sessionOverrides.cpu > 0
		) {
			config.cpu = sessionOverrides.cpu;
		}
		if (
			typeof sessionOverrides.memoryMb === "number" &&
			Number.isFinite(sessionOverrides.memoryMb) &&
			sessionOverrides.memoryMb > 0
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
		trustWarnings,
		envOverrides,
	};
}
