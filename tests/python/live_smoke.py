#!/usr/bin/env python3
"""Live Modal cloud E2E smoke test (NOT collected by offline pytest).

Verifies:
1. Spawning `bin/pi-modal-bridge` against real Modal cloud.
2. Booting a sandbox, seeding `/workspace` (excluding `.env`), and writing a file.
3. Hot-swapping via `reconfigure` (`cpu=2`, `ports=[8765]`) with filesystem preservation.
4. Serving `/workspace` via `python3 -m http.server 8765` over the Modal encrypted HTTPS tunnel.
5. Fetching `https://<tunnel>/` from the host and verifying HTTP 200 + preserved content.
6. Clean `stop` teardown (even on failure).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_BIN = REPO_ROOT / "bin" / "pi-modal-bridge"


class LiveBridgeClient:
    def __init__(self) -> None:
        env = os.environ.copy()
        env.pop("PI_MODAL_BACKEND", None)
        self.proc = subprocess.Popen(
            [str(BRIDGE_BIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._lock = threading.Lock()
        self._next_id = 1
        self._responses: dict[str, queue.Queue[dict[str, Any]]] = {}
        self.output_chunks: dict[str, list[str]] = {}
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("event") == "output":
                req_id = str(msg.get("id") or "")
                if msg.get("dataB64") is not None:
                    chunk_text = base64.b64decode(msg["dataB64"]).decode("utf-8", errors="replace")
                else:
                    chunk_text = str(msg.get("data") or "")
                with self._lock:
                    self.output_chunks.setdefault(req_id, []).append(chunk_text)
            elif msg.get("event") == "state":
                print(
                    f"[state] state={msg.get('state')} activity={msg.get('activity')}"
                    f" cpu={msg.get('cpu')} tunnels={msg.get('tunnels')}",
                    flush=True,
                )
            else:
                req_id = str(msg.get("id") or "")
                with self._lock:
                    q = self._responses.get(req_id)
                if q is not None:
                    q.put(msg)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        with self._lock:
            req_id = f"live-{self._next_id}"
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue()
            self._responses[req_id] = q
            self.output_chunks[req_id] = []
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"id": req_id, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        resp = q.get(timeout=timeout)
        with self._lock:
            self._responses.pop(req_id, None)
        if not resp.get("ok"):
            raise RuntimeError(f"RPC {method} failed: {resp.get('error')}")
        return resp["result"]

    def close(self) -> None:
        try:
            self.call("stop", {}, timeout=30.0)
        except (OSError, RuntimeError, TimeoutError, queue.Empty) as exc:
            print(f"[cleanup] stop warning: {exc}", file=sys.stderr)
        if self.proc.stdin:
            with contextlib.suppress(OSError):
                self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5.0)


def fetch_with_retry(url: str, timeout_total: float = 30.0) -> tuple[int, str]:
    deadline = time.monotonic() + timeout_total
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                return int(resp.status), resp.read().decode("utf-8", errors="replace")
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            time.sleep(1.5)
    raise RuntimeError(f"Failed to fetch {url} within {timeout_total}s: {last_err}")


def main() -> int:
    print(f"Running live Modal smoke test via {BRIDGE_BIN}", flush=True)
    with tempfile.TemporaryDirectory(prefix="pi-modal-live-smoke-") as tmp:
        ws = Path(tmp)
        (ws / "seed.txt").write_text("seeded-from-host\n", encoding="utf-8")
        (ws / ".env").write_text("SHOULD_NOT_SYNC=1\n", encoding="utf-8")

        client = LiveBridgeClient()
        try:
            cfg = client.call(
                "configure",
                {
                    "cwd": str(ws),
                    "mode": "bash",
                    "cpu": 1,
                    "memoryMb": 1024,
                    "idleTimeoutSec": 300,
                    "sandboxTimeoutSec": 600,
                    "syncDotEnv": False,
                },
            )
            assert cfg["state"] == "cold", cfg

            # 1. Boot sandbox, verify seed + .env isolation, create marker file for hot-swap test.
            res1 = client.call(
                "exec_bash",
                {
                    "command": (
                        "test -f /workspace/seed.txt && "
                        "test ! -e /workspace/.env && "
                        "echo 'pi-modal-hotswap-ok' > /workspace/index.html && "
                        "nohup python3 -m http.server 8765 --bind 0.0.0.0 --directory /workspace "
                        ">/tmp/http-pre.log 2>&1 </dev/null &"
                    ),
                    "cwd": "/workspace",
                    "syncPush": False,
                    "syncPull": False,
                },
                timeout=300.0,
            )
            assert res1["exitCode"] == 0, res1
            st_before = client.call("status", {})
            sb_before = st_before["sandboxId"]
            print(f"[boot] sandboxId={sb_before}", flush=True)

            # 2. Hot-swap via reconfigure: scale CPU to 2 + expose encrypted port 8765.
            rec = client.call(
                "reconfigure",
                {"cpu": 2, "ports": [8765]},
                timeout=300.0,
            )
            assert rec["hotSwapped"] is True, rec
            assert rec["cpu"] == 2.0, rec
            assert rec["sandboxId"] != sb_before, rec
            tunnel_url = rec["tunnels"].get("8765")
            assert tunnel_url and tunnel_url.startswith("https://"), rec
            print(f"[hotswap] sandboxId={rec['sandboxId']} tunnel={tunnel_url}", flush=True)

            # 3. Verify /workspace/index.html survived hot-swap and start http.server on port 8765.
            res2 = client.call(
                "exec_bash",
                {
                    "command": (
                        "grep -q 'pi-modal-hotswap-ok' /workspace/index.html && "
                        "nohup python3 -m http.server 8765 --bind 0.0.0.0 --directory /workspace "
                        ">/tmp/http.log 2>&1 </dev/null & "
                        "sleep 1 && curl -sf http://127.0.0.1:8765/ >/dev/null"
                    ),
                    "cwd": "/workspace",
                    "syncPush": False,
                    "syncPull": False,
                },
                timeout=60.0,
            )
            assert res2["exitCode"] == 0, res2

            # 4. Fetch https://<tunnel>/ from host and verify HTTP 200 + preserved file content.
            status_code, body = fetch_with_retry(tunnel_url, timeout_total=30.0)
            assert status_code == 200, f"Unexpected HTTP status {status_code}"
            assert "pi-modal-hotswap-ok" in body, f"Unexpected tunnel body: {body!r}"
            print(f"[tunnel] HTTP {status_code} body={body.strip()!r}", flush=True)

            print("LIVE MODAL SMOKE PASSED", flush=True)
            return 0
        finally:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
