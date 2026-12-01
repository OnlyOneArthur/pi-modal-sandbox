import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, it } from "node:test";
import { ModalBridgeClient } from "../../src/bridge-client.ts";
import { DEFAULT_MODAL_CONFIG, cloneConfig } from "../../src/config.ts";

function createMockBridge(scriptBody: string): string {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pi-modal-bridge-mock-"));
	const jsPath = path.join(dir, "mock-bridge.mjs");
	const binPath = path.join(dir, "pi-modal-bridge");
	fs.writeFileSync(jsPath, scriptBody, "utf-8");
	fs.writeFileSync(
		binPath,
		`#!/bin/sh\nexec "${process.execPath}" "${jsPath}" "$@"\n`,
		{ mode: 0o755 },
	);
	return binPath;
}

describe("ModalBridgeClient hardening", () => {
	it("swallows EPIPE on dead child stdin without crashing the process", async () => {
		const bin = createMockBridge(`
			// Exit immediately before the parent finishes writing to stdin.
			process.exit(1);
		`);

		const uncaught: Error[] = [];
		const onUncaught = (err: Error): void => {
			uncaught.push(err);
		};
		process.on("uncaughtException", onUncaught);

		const client = new ModalBridgeClient({ bridgeBin: bin });
		try {
			await assert.rejects(() => client.status(), /Modal bridge|EPIPE|not writable/i);
			await new Promise((r) => setTimeout(r, 80));
			assert.equal(uncaught.length, 0);
		} finally {
			process.off("uncaughtException", onUncaught);
			await client.stopAndClose();
		}
	});

	it("ignores stale close events from a previous child after stopAndClose and immediate respawn", async () => {
		const bin = createMockBridge(`
			import * as readline from "node:readline";
			const pid = process.pid;
			process.on("SIGTERM", () => {
				// Delay exit so a new child can already be spawned before this child closes.
				setTimeout(() => process.exit(0), 180);
			});
			const rl = readline.createInterface({ input: process.stdin });
			rl.on("line", (line) => {
				const req = JSON.parse(line);
				if (req.method === "stop") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { state: "cold" } }) + "\\n");
					return;
				}
				if (req.method === "status") {
					process.stdout.write(JSON.stringify({
						id: req.id,
						ok: true,
						result: { state: "running", sandboxId: "pid-" + pid },
					}) + "\\n");
				}
			});
		`);

		const client = new ModalBridgeClient({ bridgeBin: bin });
		try {
			const first = await client.status();
			assert.ok(first.sandboxId?.startsWith("pid-"));

			// Start stopAndClose; detach occurs right after stop RPC while child 1 delays SIGTERM exit by 180ms.
			const stopPromise = client.stopAndClose();

			// Wait briefly for the stop RPC to complete and detach proc, then immediately respawn child 2
			// BEFORE child 1 has exited.
			await new Promise((r) => setTimeout(r, 40));
			const second = await client.status();
			assert.ok(second.sandboxId?.startsWith("pid-"));
			assert.notEqual(second.sandboxId, first.sandboxId);

			// Wait for child 1 to finish exiting and emit its close event.
			await stopPromise;
			await new Promise((r) => setTimeout(r, 100));

			// Child 2 must still be alive and unaffected by child 1's close event!
			assert.equal(client.isRunning(), true);
			const third = await client.status();
			assert.equal(third.sandboxId, second.sandboxId);
		} finally {
			await client.stopAndClose();
		}
	});

	it("coalesces concurrent ensureConfigured calls and skips redundant status() RPCs", async () => {
		const bin = createMockBridge(`
			import * as readline from "node:readline";
			const counts = {};
			const rl = readline.createInterface({ input: process.stdin });
			rl.on("line", (line) => {
				const req = JSON.parse(line);
				counts[req.method] = (counts[req.method] || 0) + 1;
				if (req.method === "configure") {
					setTimeout(() => {
						process.stdout.write(JSON.stringify({
							id: req.id,
							ok: true,
							result: {
								state: "cold",
								cpu: req.params.cpu,
								memoryMb: req.params.memoryMb,
								gpu: req.params.gpu,
								ports: req.params.ports,
								volumes: req.params.volumes,
							},
						}) + "\\n");
					}, 40);
					return;
				}
				if (req.method === "get_counts") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: counts }) + "\\n");
					return;
				}
				if (req.method === "stop") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { state: "cold" } }) + "\\n");
				}
			});
		`);

		const client = new ModalBridgeClient({ bridgeBin: bin });
		const cfg = cloneConfig(DEFAULT_MODAL_CONFIG);
		try {
			const [s1, s2, s3] = await Promise.all([
				client.ensureConfigured("/tmp/repo", "full", cfg),
				client.ensureConfigured("/tmp/repo", "full", cfg),
				client.ensureConfigured("/tmp/repo", "full", cfg),
			]);
			assert.equal(s1.cpu, cfg.cpu);
			assert.equal(s2.cpu, cfg.cpu);
			assert.equal(s3.cpu, cfg.cpu);

			// Subsequent call with identical signature returns cached status without RPCs.
			const cached = await client.ensureConfigured("/tmp/repo", "full", cfg);
			assert.equal(cached.cpu, cfg.cpu);

			const counts = await client.call<Record<string, number>>("get_counts");
			assert.equal(counts.configure, 1);
			assert.equal(counts.status ?? 0, 0);

			// Changing config triggers a fresh configure RPC.
			const updatedCfg = { ...cfg, cpu: 8 };
			const s4 = await client.ensureConfigured("/tmp/repo", "full", updatedCfg);
			assert.equal(s4.cpu, 8);
			const countsAfter = await client.call<Record<string, number>>("get_counts");
			assert.equal(countsAfter.configure, 2);
		} finally {
			await client.stopAndClose();
		}
	});

	it("rejects promptly on AbortSignal and timeoutMs and sends best-effort cancel on execBash abort", async () => {
		const bin = createMockBridge(`
			import * as readline from "node:readline";
			const cancelledIds = [];
			const rl = readline.createInterface({ input: process.stdin });
			rl.on("line", (line) => {
				const req = JSON.parse(line);
				if (req.method === "exec_bash" || req.method === "fs_op") {
					// Intentionally hang until cancelled or timed out.
					return;
				}
				if (req.method === "cancel") {
					cancelledIds.push(req.params.targetId);
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { cancelled: true } }) + "\\n");
					return;
				}
				if (req.method === "get_cancelled") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { cancelledIds } }) + "\\n");
					return;
				}
				if (req.method === "stop") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { state: "cold" } }) + "\\n");
				}
			});
		`);

		const client = new ModalBridgeClient({ bridgeBin: bin });
		try {
			// Pre-aborted signal rejects immediately without spawning.
			const preAborted = new AbortController();
			preAborted.abort();
			await assert.rejects(
				() => client.fsOp({ op: "stat", path: "/workspace" }, { signal: preAborted.signal }),
				/aborted/,
			);
			assert.equal(client.isRunning(), false);

			// Mid-flight abort on execBash rejects promptly AND notifies bridge via cancel RPC.
			const bashAbort = new AbortController();
			const bashPromise = client.execBash(
				{ command: "sleep 60", cwd: "/workspace" },
				{ signal: bashAbort.signal },
			);
			setTimeout(() => bashAbort.abort(), 30);
			await assert.rejects(() => bashPromise, /aborted/);

			await new Promise((r) => setTimeout(r, 50));
			const cancelled = await client.call<{ cancelledIds: string[] }>("get_cancelled");
			assert.equal(cancelled.cancelledIds.length, 1);

			// Mid-flight abort on fsOp rejects promptly.
			const fsAbort = new AbortController();
			const fsAbortPromise = client.fsOp(
				{ op: "read", path: "/workspace/file.txt" },
				{ signal: fsAbort.signal },
			);
			setTimeout(() => fsAbort.abort(), 30);
			await assert.rejects(() => fsAbortPromise, /aborted/);

			// timeoutMs on fsOp rejects promptly with timeout error.
			await assert.rejects(
				() => client.fsOp({ op: "stat", path: "/workspace" }, { timeoutMs: 80 }),
				/timed out after 80ms/,
			);
		} finally {
			await client.stopAndClose();
		}
	});

	it("escalates stopAndClose from SIGTERM to SIGKILL when a child refuses to exit", async () => {
		const bin = createMockBridge(`
			import * as readline from "node:readline";
			process.on("SIGTERM", () => {
				// Deliberately ignore SIGTERM to exercise SIGKILL escalation.
			});
			const keepAlive = setInterval(() => {}, 10_000);
			const rl = readline.createInterface({ input: process.stdin });
			rl.on("line", (line) => {
				const req = JSON.parse(line);
				if (req.method === "status") {
					process.stdout.write(JSON.stringify({
						id: req.id,
						ok: true,
						result: { state: "running", sandboxId: String(process.pid) },
					}) + "\\n");
					return;
				}
				if (req.method === "stop") {
					process.stdout.write(JSON.stringify({ id: req.id, ok: true, result: { state: "cold" } }) + "\\n");
				}
			});
			void keepAlive;
		`);

		const client = new ModalBridgeClient({ bridgeBin: bin });
		const st = await client.status();
		const childPid = Number(st.sandboxId);
		assert.ok(Number.isInteger(childPid) && childPid > 0);

		const start = Date.now();
		await client.stopAndClose();
		const elapsedMs = Date.now() - start;
		assert.ok(elapsedMs >= 1800 && elapsedMs < 5000, `unexpected stopAndClose elapsed=${elapsedMs}ms`);
		assert.equal(client.isRunning(), false);

		// Give the OS a brief moment to reap the SIGKILLed child, then verify it is gone.
		await new Promise((r) => setTimeout(r, 80));
		assert.throws(() => process.kill(childPid, 0), /ESRCH/);
	});
});
