import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, it } from "node:test";
import {
	MODAL_WORKER_AGENT_NAME,
	MODAL_WORKER_DEFAULT_TIMEOUT_MS,
	MODAL_WORKER_SYSTEM_PROMPT,
	registerModalSubagentIfSafe,
	RUNTIME_AGENT_REGISTER_EVENT,
	type RuntimeAgentRegisterRequest,
} from "../../src/subagent.ts";
import {
	computeRatePerSec,
	formatComputeSpec,
	formatCostUsd,
	formatDuration,
	MODAL_CPU_RATE_PER_SEC,
	MODAL_GPU_RATES_PER_SEC,
	MODAL_MEMORY_GIB_RATE_PER_SEC,
	ModalTelemetry,
	parseGpuRatePerSec,
} from "../../src/telemetry.ts";
import { HostToolToggleManager } from "../../src/tools.ts";

describe("telemetry billing math and widget formatting", () => {
	it("computes per-second rates including GPU :count multipliers", () => {
		assert.equal(parseGpuRatePerSec(null), 0);
		assert.equal(parseGpuRatePerSec("H100"), MODAL_GPU_RATES_PER_SEC.H100);
		assert.equal(parseGpuRatePerSec("h100:2"), (MODAL_GPU_RATES_PER_SEC.H100 ?? 0) * 2);
		assert.equal(parseGpuRatePerSec("A100-80GB:4"), (MODAL_GPU_RATES_PER_SEC["A100-80GB"] ?? 0) * 4);
		assert.equal(parseGpuRatePerSec("UNKNOWN_GPU"), 0);

		const rate = computeRatePerSec({ cpu: 4, memoryMb: 8192, gpu: "T4" });
		const expected =
			4 * MODAL_CPU_RATE_PER_SEC + 8 * MODAL_MEMORY_GIB_RATE_PER_SEC + (MODAL_GPU_RATES_PER_SEC.T4 ?? 0);
		assert.ok(Math.abs(rate - expected) < 1e-12);
	});

	it("bills active running segments only across cold -> running -> hot-swap -> hibernated -> running", () => {
		let nowMs = 1_000_000;
		const telemetry = new ModalTelemetry({
			now: () => nowMs,
			initialSpec: { cpu: 4, memoryMb: 8192, gpu: null },
		});

		// 1. Cold for 60s -> zero active time & zero cost
		telemetry.update({ mode: "bash", state: "cold" }, nowMs);
		nowMs += 60_000;
		let snap = telemetry.getSnapshot(nowMs);
		assert.equal(snap.activeUptimeMs, 0);
		assert.equal(snap.estimatedCostUsd, 0);
		assert.equal(telemetry.isBillingActive(), false);

		// 2. Running CPU-only (4c / 8GiB) for 100s
		telemetry.update({ state: "running", activity: "running bash" }, nowMs);
		assert.equal(telemetry.isBillingActive(), true);
		nowMs += 100_000;
		const rate1 = computeRatePerSec({ cpu: 4, memoryMb: 8192, gpu: null });
		const cost1 = 100 * rate1;

		// 3. Hot-swap to 8c / 16GiB / H100 while still running, run for 50s
		telemetry.update({ state: "running", cpu: 8, memoryMb: 16384, gpu: "H100" }, nowMs);
		nowMs += 50_000;
		const rate2 = computeRatePerSec({ cpu: 8, memoryMb: 16384, gpu: "H100" });
		const cost2 = 50 * rate2;

		// 4. Hibernate for 300s -> billing pauses completely
		telemetry.update({ state: "hibernated" }, nowMs);
		assert.equal(telemetry.isBillingActive(), false);
		nowMs += 300_000;
		snap = telemetry.getSnapshot(nowMs);
		assert.equal(snap.activeUptimeMs, 150_000);
		assert.ok(Math.abs(snap.estimatedCostUsd - (cost1 + cost2)) < 1e-12);

		// 5. Resume running on H100:2 for 10s
		telemetry.update({ state: "running", gpu: "H100:2" }, nowMs);
		nowMs += 10_000;
		const rate3 = computeRatePerSec({ cpu: 8, memoryMb: 16384, gpu: "H100:2" });
		const cost3 = 10 * rate3;

		snap = telemetry.getSnapshot(nowMs);
		assert.equal(snap.activeUptimeMs, 160_000);
		assert.equal(snap.segmentsCount, 3);
		assert.ok(Math.abs(snap.estimatedCostUsd - (cost1 + cost2 + cost3)) < 1e-12);
	});

	it("formats fractional CPUs cleanly, truncates widget lines to maxWidth, and hides when off/disabled", () => {
		assert.equal(formatDuration(9_500), "9s");
		assert.equal(formatDuration(125_000), "2m05s");
		assert.equal(formatDuration(3_720_000), "1h02m");
		assert.equal(formatComputeSpec({ cpu: 4, memoryMb: 8192, gpu: null }), "4c/8G");
		assert.equal(formatComputeSpec({ cpu: 0.5, memoryMb: 512, gpu: null }), "0.5c/0.5G");
		assert.equal(formatComputeSpec({ cpu: 1.3333, memoryMb: 2048, gpu: null }), "1.33c/2G");
		assert.equal(formatComputeSpec({ cpu: 8, memoryMb: 16384, gpu: "H100" }), "8c/16G/H100");
		assert.equal(formatCostUsd(0.1234), "~$0.1234");
		assert.equal(formatCostUsd(0.1234, true), "~$0.1234 (?)");

		let nowMs = 5_000;
		const telemetry = new ModalTelemetry({
			now: () => nowMs,
			initialSpec: { cpu: 4, memoryMb: 8192, gpu: null },
		});

		// mode=off -> undefined clears widget
		assert.equal(telemetry.formatWidgetLines(nowMs), undefined);
		assert.equal(telemetry.formatFooterStatus(nowMs), "modal:off");

		telemetry.update(
			{
				mode: "full",
				state: "running",
				activity: "running bash",
				tunnels: { "8765": "https://demo-8765.modal.host" },
			},
			nowMs,
		);
		nowMs += 15_000;

		const lines = telemetry.formatWidgetLines(nowMs);
		assert.ok(Array.isArray(lines));
		assert.equal(lines.length, 2);
		assert.match(lines[0] ?? "", /Modal \[full \| running\]/);
		assert.match(lines[0] ?? "", /4c\/8G/);
		assert.match(lines[0] ?? "", /uptime 15s/);
		assert.match(lines[0] ?? "", /~\$\d+\.\d{4}$/);
		assert.match(lines[1] ?? "", /activity: running bash/);
		assert.match(lines[1] ?? "", /8765->https:\/\/demo-8765\.modal\.host/);

		// Width truncation caps each line cleanly with trailing ellipsis
		const truncated = telemetry.formatWidgetLines(nowMs, 24);
		assert.ok(Array.isArray(truncated));
		assert.equal(truncated.length, 2);
		for (const line of truncated) {
			assert.equal(line.length, 24);
			assert.ok(line.endsWith("…"));
		}

		// Generous maxWidth leaves lines untouched
		assert.deepEqual(telemetry.formatWidgetLines(nowMs, 500), lines);

		const footer = telemetry.formatFooterStatus(nowMs);
		assert.match(footer, /modal:full \[running\] 4c\/8G 1t ~\$\d+\.\d{4}$/);

		// widget disabled -> cleared
		telemetry.update({ widgetEnabled: false }, nowMs);
		assert.equal(telemetry.formatWidgetLines(nowMs), undefined);
	});

	it("resets accumulated billing, tunnels, and state via reset()", () => {
		let nowMs = 10_000;
		const telemetry = new ModalTelemetry({
			now: () => nowMs,
			initialSpec: { cpu: 2, memoryMb: 4096, gpu: null },
		});

		telemetry.update(
			{
				mode: "full",
				state: "running",
				cpu: 8,
				memoryMb: 16384,
				gpu: "H100",
				activity: "running bash",
				ports: [3000],
				tunnels: { "3000": "https://demo-3000.modal.host" },
				volumes: { "/data": "train-data" },
				sandboxId: "sb-123",
				snapshotImageId: "im-456",
			},
			nowMs,
		);
		nowMs += 60_000;
		assert.ok(telemetry.getSnapshot(nowMs).estimatedCostUsd > 0);

		telemetry.reset({ cpu: 4, memoryMb: 8192, gpu: null });
		const snap = telemetry.getSnapshot(nowMs);
		assert.equal(snap.mode, "off");
		assert.equal(snap.state, "cold");
		assert.deepEqual(snap.spec, { cpu: 4, memoryMb: 8192, gpu: null });
		assert.equal(snap.activeUptimeMs, 0);
		assert.equal(snap.estimatedCostUsd, 0);
		assert.equal(snap.segmentsCount, 0);
		assert.equal(telemetry.isBillingActive(), false);
		assert.equal(snap.activity, null);
		assert.deepEqual(snap.ports, []);
		assert.deepEqual(snap.tunnels, {});
		assert.deepEqual(snap.volumes, {});
		assert.equal(snap.sandboxId, null);
		assert.equal(snap.snapshotImageId, null);
	});

	it("marks cost with (?) when GPU rate is unknown", () => {
		let nowMs = 0;
		const telemetry = new ModalTelemetry({ now: () => nowMs });
		telemetry.update(
			{
				mode: "bash",
				state: "running",
				cpu: 4,
				memoryMb: 8192,
				gpu: "UNKNOWN-GPU",
			},
			nowMs,
		);
		nowMs += 30_000;

		const footer = telemetry.formatFooterStatus(nowMs);
		assert.match(footer, /~\$\d+\.\d{4} \(\?\)$/);
		const lines = telemetry.formatWidgetLines(nowMs);
		assert.ok(lines?.[0]);
		assert.match(lines[0], /~\$\d+\.\d{4} \(\?\)$/);
	});
});

describe("modal-worker runtime subagent registration collision guard", () => {
	function createFakeEventBus(onEmit?: (channel: string, payload: unknown) => void) {
		const emitted: Array<{ channel: string; payload: unknown }> = [];
		return {
			emitted,
			events: {
				emit(channel: string, payload: unknown): void {
					emitted.push({ channel, payload });
					onEmit?.(channel, payload);
				},
				on(_channel: string, _handler: (data: unknown) => void): () => void {
					return () => {};
				},
			},
		};
	}

	it("reflects configurable credential filtering in MODAL_WORKER_SYSTEM_PROMPT", () => {
		assert.ok(
			MODAL_WORKER_SYSTEM_PROMPT.includes(
				"credential files are filtered according to your Modal config",
			),
		);
		assert.ok(!MODAL_WORKER_SYSTEM_PROMPT.includes(".env are intentionally omitted"));
	});

	it("skips registration when <agentDir>/agents/modal-worker.md exists", () => {
		const root = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-subagent-"));
		const agentDir = path.join(root, "agent");
		const projectDir = path.join(root, "project");
		const existing = path.join(agentDir, "agents", "modal-worker.md");
		fs.mkdirSync(path.dirname(existing), { recursive: true });
		fs.mkdirSync(projectDir, { recursive: true });
		fs.writeFileSync(existing, "# existing user agent\n");

		try {
			const bus = createFakeEventBus();
			const res = registerModalSubagentIfSafe(
				{ events: bus.events },
				projectDir,
				{ PI_CODING_AGENT_DIR: agentDir },
				"/opt/pi-modal",
			);
			assert.deepEqual(res, { status: "skipped-file-exists", path: existing });
			assert.equal(bus.emitted.length, 0);
		} finally {
			fs.rmSync(root, { recursive: true, force: true });
		}
	});

	it("skips registration when <cwd>/.pi/agents/modal-worker.md exists", () => {
		const root = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-subagent-"));
		const agentDir = path.join(root, "agent");
		const projectDir = path.join(root, "project");
		const existing = path.join(projectDir, ".pi", "agents", "modal-worker.md");
		fs.mkdirSync(agentDir, { recursive: true });
		fs.mkdirSync(path.dirname(existing), { recursive: true });
		fs.writeFileSync(existing, "# existing project agent\n");

		try {
			const bus = createFakeEventBus();
			const res = registerModalSubagentIfSafe(
				{ events: bus.events },
				projectDir,
				{ PI_CODING_AGENT_DIR: agentDir },
				"/opt/pi-modal",
			);
			assert.deepEqual(res, { status: "skipped-file-exists", path: existing });
			assert.equal(bus.emitted.length, 0);
		} finally {
			fs.rmSync(root, { recursive: true, force: true });
		}
	});

	it("emits pi-subagents runtime register event when no modal-worker.md file exists", () => {
		const root = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-subagent-"));
		const agentDir = path.join(root, "agent");
		const projectDir = path.join(root, "project");
		fs.mkdirSync(agentDir, { recursive: true });
		fs.mkdirSync(projectDir, { recursive: true });

		let disposed = false;
		try {
			const bus = createFakeEventBus((channel, payload) => {
				if (channel === RUNTIME_AGENT_REGISTER_EVENT) {
					const req = payload as RuntimeAgentRegisterRequest;
					req.result = {
						ok: true,
						registration: {
							dispose: () => {
								disposed = true;
							},
						},
					};
				}
			});

			const res = registerModalSubagentIfSafe(
				{ events: bus.events },
				projectDir,
				{ PI_CODING_AGENT_DIR: agentDir },
				"/opt/pi-modal",
			);

			assert.equal(bus.emitted.length, 1);
			assert.equal(bus.emitted[0]?.channel, RUNTIME_AGENT_REGISTER_EVENT);

			const req = bus.emitted[0]?.payload as RuntimeAgentRegisterRequest;
			assert.equal(req.version, 1);
			assert.equal(req.name, MODAL_WORKER_AGENT_NAME);
			assert.equal(req.definition.defaultTimeoutMs, MODAL_WORKER_DEFAULT_TIMEOUT_MS);
			assert.equal(req.definition.runner.type, "external-cli");
			assert.equal(req.definition.runner.command, path.join("/opt/pi-modal", "bin", "pi-modal-worker"));
			assert.equal(req.definition.runner.promptDelivery, "stdin");

			assert.equal(res.status, "registered");
			if (res.status === "registered") {
				res.dispose?.();
				assert.equal(disposed, true);
			}
		} finally {
			fs.rmSync(root, { recursive: true, force: true });
		}
	});

	it("reports unavailable cleanly when pi-subagents is not listening", () => {
		const root = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-subagent-"));
		const agentDir = path.join(root, "agent");
		const projectDir = path.join(root, "project");
		fs.mkdirSync(agentDir, { recursive: true });
		fs.mkdirSync(projectDir, { recursive: true });

		try {
			const bus = createFakeEventBus();
			const res = registerModalSubagentIfSafe(
				{ events: bus.events },
				projectDir,
				{ PI_CODING_AGENT_DIR: agentDir },
				"/opt/pi-modal",
			);
			assert.equal(res.status, "unavailable");
			assert.equal(bus.emitted.length, 1);
		} finally {
			fs.rmSync(root, { recursive: true, force: true });
		}
	});
});

describe("HostToolToggleManager", () => {
	it("hides host-only FS tools when entering full mode and restores them on exit", () => {
		let active = ["read", "bash", "ffgrep", "lens_diagnostics", "ast_grep_search"];
		const fakePi = {
			getActiveTools: () => [...active],
			setActiveTools: (names: string[]) => {
				active = [...names];
			},
		};

		const mgr = new HostToolToggleManager();
		const hidden = mgr.hideForFullMode(fakePi);
		assert.deepEqual(hidden, ["ffgrep", "lens_diagnostics", "ast_grep_search"]);
		assert.deepEqual(active, ["read", "bash"]);

		// Second call while already hidden is a no-op and preserves saved list
		assert.deepEqual(mgr.hideForFullMode(fakePi), []);
		assert.equal(mgr.getHiddenTools().length, 3);

		// Restore brings all hidden tools back
		const restored = mgr.restore(fakePi);
		assert.deepEqual(restored, ["ffgrep", "lens_diagnostics", "ast_grep_search"]);
		assert.deepEqual(active, ["read", "bash", "ffgrep", "lens_diagnostics", "ast_grep_search"]);
		assert.equal(mgr.getHiddenTools().length, 0);
	});
});
