import type {
	ComputeSegment,
	ComputeSpec,
	ModalMode,
	SandboxState,
	TelemetrySnapshot,
} from "./types.ts";

/** Published Modal per-second compute rates (USD/s). */
export const MODAL_CPU_RATE_PER_SEC = 0.0000131;
export const MODAL_MEMORY_GIB_RATE_PER_SEC = 0.00000222;

export const MODAL_GPU_RATES_PER_SEC: Readonly<Record<string, number>> = {
	T4: 0.000164,
	L4: 0.000222,
	A10G: 0.000306,
	L40S: 0.000542,
	A100: 0.000583,
	"A100-40GB": 0.000583,
	"A100-80GB": 0.000694,
	H100: 0.001097,
	H200: 0.001261,
	B200: 0.001736,
};

export function parseGpuRatePerSec(gpu: string | null | undefined): number {
	if (!gpu) return 0;
	const trimmed = gpu.trim();
	if (!trimmed) return 0;

	const colonIdx = trimmed.indexOf(":");
	const baseRaw = colonIdx >= 0 ? trimmed.slice(0, colonIdx) : trimmed;
	const countRaw = colonIdx >= 0 ? trimmed.slice(colonIdx + 1) : "";

	const base = baseRaw.trim().toUpperCase();
	const unitRate = MODAL_GPU_RATES_PER_SEC[base] ?? 0;
	if (unitRate <= 0) return 0;

	if (!countRaw.trim()) return unitRate;
	const count = Number(countRaw.trim());
	if (!Number.isFinite(count) || count <= 0) return unitRate;
	return unitRate * count;
}

export function hasUnknownGpuRate(gpu: string | null | undefined): boolean {
	return typeof gpu === "string" && gpu.trim().length > 0 && parseGpuRatePerSec(gpu) === 0;
}

export function computeRatePerSec(spec: ComputeSpec): number {
	const cpuCost = Math.max(0, spec.cpu) * MODAL_CPU_RATE_PER_SEC;
	const memGiB = Math.max(0, spec.memoryMb) / 1024;
	const memCost = memGiB * MODAL_MEMORY_GIB_RATE_PER_SEC;
	const gpuCost = parseGpuRatePerSec(spec.gpu);
	return cpuCost + memCost + gpuCost;
}

export function formatDuration(ms: number): string {
	const totalSec = Math.max(0, Math.floor(ms / 1000));
	const hours = Math.floor(totalSec / 3600);
	const mins = Math.floor((totalSec % 3600) / 60);
	const secs = totalSec % 60;
	if (hours > 0) {
		return `${hours}h${String(mins).padStart(2, "0")}m`;
	}
	if (mins > 0) {
		return `${mins}m${String(secs).padStart(2, "0")}s`;
	}
	return `${secs}s`;
}

export function formatCostUsd(usd: number, unknownGpu = false): string {
	const base = `~$${Math.max(0, usd).toFixed(4)}`;
	return unknownGpu ? `${base} (?)` : base;
}

export function formatComputeSpec(spec: ComputeSpec): string {
	const memGiB = spec.memoryMb / 1024;
	const memStr = Number.isInteger(memGiB) ? `${memGiB}G` : `${memGiB.toFixed(1)}G`;
	const cpuStr = Number.isInteger(spec.cpu) ? `${spec.cpu}c` : `${Number(spec.cpu.toFixed(2))}c`;
	return spec.gpu ? `${cpuStr}/${memStr}/${spec.gpu}` : `${cpuStr}/${memStr}`;
}

function truncateLine(line: string, maxWidth?: number): string {
	if (maxWidth === undefined || !Number.isFinite(maxWidth) || maxWidth <= 0) {
		return line;
	}
	const width = Math.floor(maxWidth);
	if (width <= 0 || line.length <= width) {
		return line;
	}
	if (width === 1) {
		return "…";
	}
	return `${line.slice(0, width - 1)}…`;
}

export interface TelemetryUpdatePatch {
	mode?: ModalMode;
	state?: SandboxState;
	cpu?: number;
	memoryMb?: number;
	gpu?: string | null;
	activity?: string | null;
	ports?: number[];
	volumes?: Record<string, string>;
	tunnels?: Record<string, string>;
	sandboxId?: string | null;
	snapshotImageId?: string | null;
	widgetEnabled?: boolean;
}

export interface ModalTelemetryOptions {
	now?: () => number;
	initialSpec?: ComputeSpec;
	widgetEnabled?: boolean;
}

interface ActiveSegment {
	startMs: number;
	spec: ComputeSpec;
	ratePerSec: number;
}

function specsEqual(a: ComputeSpec, b: ComputeSpec): boolean {
	return a.cpu === b.cpu && a.memoryMb === b.memoryMb && (a.gpu ?? null) === (b.gpu ?? null);
}

export class ModalTelemetry {
	private readonly now: () => number;
	private readonly defaultSpec: ComputeSpec;
	private mode: ModalMode = "off";
	private state: SandboxState = "cold";
	private spec: ComputeSpec;
	private activity: string | null = null;
	private ports: number[] = [];
	private volumes: Record<string, string> = {};
	private tunnels: Record<string, string> = {};
	private sandboxId: string | null = null;
	private snapshotImageId: string | null = null;
	private widgetEnabled: boolean;
	private completedSegments: ComputeSegment[] = [];
	private activeSegment: ActiveSegment | null = null;

	constructor(options: ModalTelemetryOptions = {}) {
		this.now = options.now ?? (() => Date.now());
		this.defaultSpec = options.initialSpec
			? { ...options.initialSpec }
			: { cpu: 4, memoryMb: 8192, gpu: null };
		this.spec = { ...this.defaultSpec };
		this.widgetEnabled = options.widgetEnabled ?? true;
	}

	reset(initialSpec?: ComputeSpec): void {
		this.mode = "off";
		this.state = "cold";
		this.spec = initialSpec ? { ...initialSpec } : { ...this.defaultSpec };
		this.activity = null;
		this.ports = [];
		this.volumes = {};
		this.tunnels = {};
		this.sandboxId = null;
		this.snapshotImageId = null;
		this.completedSegments = [];
		this.activeSegment = null;
	}

	private closeActiveSegment(endMs: number): void {
		if (!this.activeSegment) return;
		const durationMs = Math.max(0, endMs - this.activeSegment.startMs);
		const costUsd = (durationMs / 1000) * this.activeSegment.ratePerSec;
		this.completedSegments.push({
			startMs: this.activeSegment.startMs,
			endMs: Math.max(this.activeSegment.startMs, endMs),
			durationMs,
			spec: { ...this.activeSegment.spec },
			ratePerSec: this.activeSegment.ratePerSec,
			costUsd,
		});
		this.activeSegment = null;
	}

	private openActiveSegment(startMs: number, spec: ComputeSpec): void {
		this.activeSegment = {
			startMs,
			spec: { ...spec },
			ratePerSec: computeRatePerSec(spec),
		};
	}

	private hasUnknownGpuCost(snap: TelemetrySnapshot): boolean {
		if (hasUnknownGpuRate(snap.spec.gpu)) return true;
		if (this.activeSegment && hasUnknownGpuRate(this.activeSegment.spec.gpu)) return true;
		return this.completedSegments.some((seg) => hasUnknownGpuRate(seg.spec.gpu));
	}

	update(patch: TelemetryUpdatePatch, timestampMs?: number): void {
		const ts = timestampMs ?? this.now();

		const nextState: SandboxState = patch.state ?? this.state;
		const nextSpec: ComputeSpec = {
			cpu: patch.cpu ?? this.spec.cpu,
			memoryMb: patch.memoryMb ?? this.spec.memoryMb,
			gpu: patch.gpu !== undefined ? patch.gpu : this.spec.gpu,
		};

		const willBeRunning = nextState === "running";
		const specChanged = !specsEqual(this.spec, nextSpec);

		if (this.activeSegment) {
			if (!willBeRunning) {
				this.closeActiveSegment(ts);
			} else if (specChanged) {
				this.closeActiveSegment(ts);
				this.openActiveSegment(ts, nextSpec);
			}
		} else if (willBeRunning) {
			this.openActiveSegment(ts, nextSpec);
		}

		this.state = nextState;
		this.spec = nextSpec;

		if (patch.mode !== undefined) this.mode = patch.mode;
		if (patch.activity !== undefined) this.activity = patch.activity;
		if (patch.ports !== undefined) this.ports = [...patch.ports];
		if (patch.volumes !== undefined) this.volumes = { ...patch.volumes };
		if (patch.tunnels !== undefined) this.tunnels = { ...patch.tunnels };
		if (patch.sandboxId !== undefined) this.sandboxId = patch.sandboxId;
		if (patch.snapshotImageId !== undefined) this.snapshotImageId = patch.snapshotImageId;
		if (patch.widgetEnabled !== undefined) this.widgetEnabled = patch.widgetEnabled;

		if (nextState === "cold" || nextState === "hibernated") {
			if (patch.tunnels === undefined) {
				this.tunnels = {};
			}
			if (patch.activity === undefined) {
				this.activity = null;
			}
		}
	}

	isBillingActive(): boolean {
		return this.activeSegment !== null;
	}

	getCompletedSegments(): readonly ComputeSegment[] {
		return this.completedSegments;
	}

	getSnapshot(timestampMs?: number): TelemetrySnapshot {
		const ts = timestampMs ?? this.now();
		let activeUptimeMs = 0;
		let estimatedCostUsd = 0;

		for (const seg of this.completedSegments) {
			activeUptimeMs += seg.durationMs;
			estimatedCostUsd += seg.costUsd;
		}

		if (this.activeSegment) {
			const openMs = Math.max(0, ts - this.activeSegment.startMs);
			activeUptimeMs += openMs;
			estimatedCostUsd += (openMs / 1000) * this.activeSegment.ratePerSec;
		}

		return {
			mode: this.mode,
			state: this.state,
			spec: { ...this.spec },
			activity: this.activity,
			ports: [...this.ports],
			volumes: { ...this.volumes },
			tunnels: { ...this.tunnels },
			sandboxId: this.sandboxId,
			snapshotImageId: this.snapshotImageId,
			widgetEnabled: this.widgetEnabled,
			activeUptimeMs,
			estimatedCostUsd,
			currentRatePerSec: this.activeSegment ? this.activeSegment.ratePerSec : 0,
			segmentsCount: this.completedSegments.length + (this.activeSegment ? 1 : 0),
		};
	}

	formatFooterStatus(timestampMs?: number): string {
		const snap = this.getSnapshot(timestampMs);
		if (snap.mode === "off") {
			return snap.state === "cold" ? "modal:off" : `modal:off (${snap.state})`;
		}
		const tunnelCount = Object.keys(snap.tunnels).length;
		const tunnelTag = tunnelCount > 0 ? ` ${tunnelCount}t` : "";
		const costStr = formatCostUsd(snap.estimatedCostUsd, this.hasUnknownGpuCost(snap));
		return `modal:${snap.mode} [${snap.state}] ${formatComputeSpec(snap.spec)}${tunnelTag} ${costStr}`;
	}

	formatWidgetLines(timestampMs?: number, maxWidth?: number): string[] | undefined {
		const snap = this.getSnapshot(timestampMs);
		if (snap.mode === "off" || !snap.widgetEnabled) {
			return undefined;
		}

		const costStr = formatCostUsd(snap.estimatedCostUsd, this.hasUnknownGpuCost(snap));
		const line1 = `Modal [${snap.mode} | ${snap.state}]  ${formatComputeSpec(snap.spec)}  uptime ${formatDuration(snap.activeUptimeMs)}  ${costStr}`;

		const parts: string[] = [];
		const activityLabel = snap.activity ?? (snap.state === "running" ? "idle" : snap.state);
		parts.push(`activity: ${activityLabel}`);

		const tunnelEntries = Object.entries(snap.tunnels);
		if (tunnelEntries.length > 0) {
			const summary = tunnelEntries.map(([port, url]) => `${port}->${url}`).join(", ");
			parts.push(`tunnels: ${summary}`);
		} else if (snap.ports.length > 0) {
			parts.push(`ports: ${snap.ports.join(",")} (cold)`);
		}

		const volumeCount = Object.keys(snap.volumes).length;
		if (volumeCount > 0) {
			parts.push(`volumes: ${volumeCount}`);
		}

		const line2 = parts.join("  |  ");
		return [truncateLine(line1, maxWidth), truncateLine(line2, maxWidth)];
	}
}
