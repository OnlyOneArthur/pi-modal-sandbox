export type ModalMode = "off" | "bash" | "full";

export type SandboxState =
	| "cold"
	| "starting"
	| "running"
	| "hibernating"
	| "hibernated"
	| "stopping"
	| "error";

export interface ModalImageConfig {
	apt: string[];
	pip: string[];
	npm: string[];
	commands: string[];
	env: Record<string, string>;
	piVersion?: string;
}

export interface ModalConfig {
	defaultMode: ModalMode;
	cpu: number;
	memoryMb: number;
	gpu: string | null;
	sandboxTimeoutSec: number;
	idleTimeoutSec: number;
	maxArchiveMb: number;
	syncDotEnv: boolean;
	allowHomeDirSync: boolean;
	widget: boolean;
	ports: number[];
	/** Map of container mountPath (e.g. "/cache/pip") -> Modal Volume name. */
	volumes: Record<string, string>;
	workerModel: string | null;
	image: ModalImageConfig;
	localCommandPrefixes: string[];
	localCommandRegexes: string[];
	trustedProjects: string[];
	hostOnlyTools: string[];
	allowLlmLocalDirective: boolean;
}

export interface ModalConfigOverrides {
	sandboxTimeoutSec?: number;
	cpu?: number;
	memoryMb?: number;
	gpu?: string | null;
	ports?: number[];
	volumes?: Record<string, string>;
	widget?: boolean;
	image?: Partial<ModalImageConfig>;
}

export interface LoadedModalConfig {
	config: ModalConfig;
	agentDir: string;
	globalConfigPath: string;
	globalConfigLoaded: boolean;
	projectConfigPath: string;
	projectConfigLoaded: boolean;
	projectTrusted: boolean;
	untrustedProjectKeys: string[];
	trustWarnings: string[];
	envOverrides: string[];
}

export interface RoutingDecision {
	target: "local" | "modal";
	command: string;
	reason: string;
}

export interface ComputeSpec {
	cpu: number;
	memoryMb: number;
	gpu: string | null;
}

export interface ComputeSegment {
	startMs: number;
	endMs: number;
	durationMs: number;
	spec: ComputeSpec;
	ratePerSec: number;
	costUsd: number;
}

export interface TelemetrySnapshot {
	mode: ModalMode;
	state: SandboxState;
	spec: ComputeSpec;
	activity: string | null;
	ports: number[];
	volumes: Record<string, string>;
	tunnels: Record<string, string>;
	sandboxId: string | null;
	snapshotImageId: string | null;
	widgetEnabled: boolean;
	activeUptimeMs: number;
	estimatedCostUsd: number;
	currentRatePerSec: number;
	segmentsCount: number;
}

export interface BridgeStatus {
	state: SandboxState;
	mode: ModalMode;
	cwd: string;
	unsafeRoot: boolean;
	sandboxId: string | null;
	snapshotImageId: string | null;
	cpu: number;
	memoryMb: number;
	gpu: string | null;
	activeOps: number;
	idleTimeoutSec: number;
	ports: number[];
	volumes: Record<string, string>;
	tunnels: Record<string, string>;
	activity: string | null;
	hotSwapped?: boolean;
}

export interface BridgeStateEvent {
	type?: "event";
	event: "state";
	state: SandboxState;
	activity?: string | null;
	cpu?: number;
	memoryMb?: number;
	gpu?: string | null;
	ports?: number[];
	volumes?: Record<string, string>;
	tunnels?: Record<string, string>;
	sandboxId?: string | null;
	snapshotImageId?: string | null;
}

export interface BridgeReconfigureParams {
	sandboxTimeoutSec?: number;
	cpu?: number;
	memoryMb?: number;
	gpu?: string | null;
	ports?: number[];
	volumes?: Record<string, string>;
	image?: ModalImageConfig;
}

export interface BridgeTunnelListResult {
	ports: number[];
	tunnels: Record<string, string>;
}

export interface BridgeExecBashParams {
	command: string;
	cwd: string;
	timeoutSec?: number;
	env?: Record<string, string>;
	syncPush?: boolean;
	syncPull?: boolean;
}

export interface BridgeExecBashResult {
	exitCode: number;
	cancelled?: boolean;
	timedOut?: boolean;
	pushedChanges?: number;
	pulledChanges?: number;
	warnings?: string[];
	warning?: string | null;
}

export type BridgeFsEntryType = "dir" | "file" | "symlink" | "other";

export interface BridgeFsLsResult {
	exists?: boolean;
	isDirectory?: boolean;
	entries?: string[];
	entryTypes?: Record<string, BridgeFsEntryType>;
}

export interface BridgeFsStatResult {
	exists?: boolean;
	isDirectory?: boolean;
}

export interface BridgeSyncResult {
	pushed?: number;
	pulled?: number;
	deleted?: number;
	changes?: number;
	warnings?: string[];
	warning?: string | null;
}

export interface DoctorBridgeReport {
	ok: boolean;
	python: string;
	piVersion: string;
	modalSdk: {
		ok: boolean;
		version: string | null;
		error: string | null;
	};
	modalAuth: {
		ok: boolean;
		source: string | null;
		error: string | null;
	};
	cloudProvider: {
		ok: boolean;
		provider: string | null;
		model: string | null;
		availableProviders: string[];
		warning: string | null;
	};
}

export type SubagentRegistrationResult =
	| { status: "skipped-file-exists"; path: string }
	| { status: "registered"; command: string; dispose?: () => void }
	| { status: "unavailable"; command: string }
	| { status: "error"; command: string; error: string };

export const GUEST_WORKSPACE = "/workspace";

/**
 * Host-filesystem-only third-party tools that bypass Pi's built-in read/write/edit/ls/find/grep
 * operations and inspect local disk directly. Hidden while in `full` mode and restored upon exit.
 */
export const HOST_FS_ONLY_TOOLS: readonly string[] = [
	"ffgrep",
	"fffind",
	"fff-multi-grep",
	"lens_diagnostics",
	"symbol_search",
	"effective_config",
	"project_report",
	"module_report",
	"read_symbol",
	"read_enclosing",
	"pi_lens_activate_tools",
	"ast_grep_search",
	"ast_grep_replace",
	"ast_grep_outline",
	"lsp_navigation",
	"lens_diagnostic_mark",
];
