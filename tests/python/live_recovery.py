#!/usr/bin/env python3
"""Live Modal recovery E2E test (NOT collected by offline pytest).

Drives real `pi --mode rpc` sessions with the extension loaded and no LLM calls
(every `/modal ...` prompt is an extension command, so disposition="handled").

Runs against real Modal by default; `PI_MODAL_BACKEND=local` exercises the same
flow offline in ~50s for ~free.

Verifies the review/recovery lifecycle across process restarts:
1. Full mode: a remote `/workspace` edit stays remote (no auto sync-back).
2. `/modal off save` in process A writes a review bundle and stops the sandbox.
3. A fresh process B lists, diffs, and applies that bundle into the original
   workspace.
4. A newer bundle is refused when the touched file changed locally after the
   baseline ("Workspace conflict ...; retained <bundle>") and the local file is
   left untouched.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EXTENSION = REPO_ROOT / "src" / "index.ts"
REVIEWS_DIRNAME = "modal-reviews"
CLOUD_TIMEOUT_SEC = 420.0


class PiRpcSession:
    """Raw JSONL RPC client. A reader thread keeps stdout drained so callers can poll."""

    def __init__(self, cwd: Path, agent_dir: Path, stderr_path: Path) -> None:
        env = os.environ.copy()
        self.root = cwd
        self.records: list[dict[str, object]] = []
        self._lock = threading.Lock()
        self._seq = 0
        self._stderr = stderr_path.open("wb")
        self.proc = subprocess.Popen(
            [
                "pi",
                "--mode",
                "rpc",
                "-ne",
                "-e",
                str(EXTENSION),
                "--no-session",
                "--agent-dir",
                str(agent_dir),
            ],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            with self._lock:
                self.records.append(record)

    def _send(self, payload: dict[str, str]) -> str:
        self._seq += 1
        req_id = str(self._seq)
        payload["id"] = req_id
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        return req_id

    def _snapshot(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self.records)

    def _await(self, predicate, timeout: float, what: str):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for record in self._snapshot():
                if predicate(record):
                    return record
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"pi exited (code={self.proc.returncode}) while waiting for {what}"
                )
            time.sleep(0.25)
        raise RuntimeError(f"timed out after {timeout}s waiting for {what}")

    def _await_notify(self, needle: str, timeout: float) -> str:
        low = needle.lower()

        def hit(record: dict[str, object]) -> bool:
            return (
                record.get("method") == "notify" and low in str(record.get("message", "")).lower()
            )

        self._await(hit, timeout, f"notification {needle!r}")
        return self.notifications

    def prompt(self, message: str, *, expect: str | None = None, timeout: float = 60.0) -> str:
        """Send an extension command; wait for its response and optionally for a notification."""
        req_id = self._send({"type": "prompt", "message": message})
        self._await(
            lambda r: r.get("type") == "response" and r.get("id") == req_id,
            timeout,
            f"response to {message!r}",
        )
        if expect is not None:
            return self._await_notify(expect, timeout)
        time.sleep(0.5)
        return self.notifications

    def bash(self, command: str, *, timeout: float = CLOUD_TIMEOUT_SEC) -> dict[str, object]:
        """Run an RPC bash command (routed through the extension's user_bash hook)."""
        req_id = self._send({"type": "bash", "command": command, "cwd": str(self.root)})
        return self._await(
            lambda r: r.get("type") == "response" and r.get("id") == req_id,
            timeout,
            f"bash response for {command!r}",
        )

    @property
    def notifications(self) -> str:
        return "\n".join(
            str(r.get("message", "")) for r in self._snapshot() if r.get("method") == "notify"
        )

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.wait(timeout=30.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                self.proc.kill()
            self.proc.wait(timeout=10.0)
        self._stderr.close()


def pending_reviews(agent_dir: Path) -> list[Path]:
    root = agent_dir / REVIEWS_DIRNAME
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def main() -> int:
    print(f"Running live recovery test via {EXTENSION}", flush=True)
    with tempfile.TemporaryDirectory(prefix="pi-modal-recovery-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        ws.mkdir()
        (ws / "seed.txt").write_text("seeded-from-host\n", encoding="utf-8")
        (ws / ".env").write_text("SHOULD_NOT_SYNC=1\n", encoding="utf-8")
        agent_dir = root / "agent"
        agent_dir.mkdir()
        log = root / "pi-rpc.stderr.log"

        # Phase 1: full mode keeps a remote-only edit out of the host workspace.
        session = PiRpcSession(ws, agent_dir, log)
        try:
            session.prompt("/modal full")
            res = session.bash(
                "echo remote-edit-1 > /workspace/remote.txt && cat /workspace/remote.txt"
            )
            assert res.get("success"), f"remote bash failed: {res}"
            print(f"[phase1] remote bash ok: {json.dumps(res.get('data'))[:200]}", flush=True)
            assert not (ws / "remote.txt").exists(), "full mode must not sync remote edits back"
            notes = session.prompt(
                "/modal off save", expect="Modal backend disabled", timeout=CLOUD_TIMEOUT_SEC
            )
            print(f"[phase1] off: {notes.splitlines()[-2:]}", flush=True)
        finally:
            session.close()

        bundles = pending_reviews(agent_dir)
        assert len(bundles) == 1, f"expected exactly one bundle, got {[b.name for b in bundles]}"
        first = bundles[0]
        print(f"[phase1] bundle={first.name}", flush=True)
        assert not (ws / "remote.txt").exists(), "bundle must not have been applied yet"
        manifest = json.loads((first / "review.json").read_text())
        assert str(ws.resolve()) == manifest["root"], manifest

        # Phase 2 (fresh process): list, diff, apply the bundle.
        session = PiRpcSession(ws, agent_dir, log)
        try:
            session.prompt("/modal review list", expect=first.name)
            print("[phase2] listed", flush=True)
            diff_notes = session.prompt(f"/modal review diff {first.name}", expect="remote.txt")
            print(f"[phase2] diff: {diff_notes.splitlines()[-2:]}", flush=True)
            session.prompt(f"/modal review apply {first.name}", timeout=CLOUD_TIMEOUT_SEC)
        finally:
            session.close()

        assert (ws / "remote.txt").read_text() == "remote-edit-1\n", (ws / "remote.txt").read_text()
        assert (ws / "seed.txt").read_text() == "seeded-from-host\n"
        assert first.exists(), "apply must keep the bundle for manual removal"
        print("[phase2] applied into workspace", flush=True)

        # Phase 3: a newer bundle is refused after an intervening local edit.
        session = PiRpcSession(ws, agent_dir, log)
        try:
            session.prompt("/modal full")
            session.bash("echo remote-edit-2 > /workspace/remote.txt")
            session.prompt(
                "/modal off save", expect="Modal backend disabled", timeout=CLOUD_TIMEOUT_SEC
            )
        finally:
            session.close()

        new_bundles = [b for b in pending_reviews(agent_dir) if b.name != first.name]
        assert len(new_bundles) == 1, [b.name for b in new_bundles]
        second = new_bundles[0]
        print(f"[phase3] bundle={second.name}", flush=True)

        (ws / "remote.txt").write_text("local-divergence\n", encoding="utf-8")
        session = PiRpcSession(ws, agent_dir, log)
        try:
            conflict_notes = session.prompt(
                f"/modal review apply {second.name}", expect="conflict", timeout=CLOUD_TIMEOUT_SEC
            )
            print(f"[phase3] conflict: {conflict_notes.splitlines()[-2:]}", flush=True)
        finally:
            session.close()

        assert second.name in conflict_notes, conflict_notes
        assert (ws / "remote.txt").read_text() == "local-divergence\n", (
            "conflict must not overwrite local work"
        )
        print("LIVE RECOVERY PASSED", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
