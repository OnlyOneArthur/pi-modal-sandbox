"""Persistent NDJSON RPC bridge between Pi extension and a warm Modal Sandbox."""

from __future__ import annotations

import argparse
import atexit
import base64
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pi_modal_core import (
    DEFAULT_CONFIG,
    DEFAULT_MAX_ARCHIVE_MB,
    EXCLUDED_WALK_DIRS,
    STDIN_CHUNK_BYTES,
    VERSION,
    ImageSpec,
    apply_sync_back,
    build_modal_image,
    build_tar_gz_for_files,
    detect_pi_version,
    format_doctor_text,
    has_modal_auth,
    is_unsafe_sync_root,
    normalize_ports,
    normalize_volume_map,
    resolve_pi_agent_dir,
    resolve_volumes,
    run_doctor_checks,
    sanitize_exec_env,
    snapshot_host_manifest,
    to_bytes,
)
from review import save_bundle

# ---------- Remote container helper scripts ----------

REMOTE_INIT_SYNC_PY = r"""
import base64, io, json, os, subprocess, sys, tarfile

payload = json.loads(sys.stdin.read())
ws = payload["workspace_dir"]
git_dir = payload["git_dir"]
tar_b64 = payload.get("tar_b64") or ""
extra_excludes = payload.get("extra_excludes") or []

os.makedirs(ws, exist_ok=True)
os.makedirs(os.path.dirname(git_dir), exist_ok=True)

if tar_b64:
    raw = base64.b64decode(tar_b64)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        tar.extractall(path=ws, filter="tar")

env = os.environ.copy()
env["GIT_DIR"] = git_dir
env["GIT_WORK_TREE"] = ws

subprocess.run(["git", "init", "-q"], env=env, check=True)
subprocess.run(["git", "config", "user.email", "pi@modal.local"], env=env, check=True)
subprocess.run(["git", "config", "user.name", "pi"], env=env, check=True)

exclude_file = os.path.join(git_dir, "info", "exclude")
os.makedirs(os.path.dirname(exclude_file), exist_ok=True)
lines = [".git/"] + [f"{d}/" for d in extra_excludes]
with open(exclude_file, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")

subprocess.run(["git", "add", "-A"], env=env, check=True)
subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "baseline"], env=env, check=True)
print("OK")
"""

REMOTE_PUSH_DELTA_PY = r"""
import base64, io, json, os, subprocess, sys, tarfile

payload = json.loads(sys.stdin.read())
ws = payload["workspace_dir"]
git_dir = payload["git_dir"]
tar_b64 = payload.get("tar_b64") or ""
deleted = payload.get("deleted") or []
changed = []

os.makedirs(ws, exist_ok=True)
for rel in deleted:
    target = os.path.join(ws, rel)
    if os.path.lexists(target) and not (os.path.isdir(target) and not os.path.islink(target)):
        try:
            os.unlink(target)
        except OSError:
            pass

if tar_b64:
    raw = base64.b64decode(tar_b64)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        changed = [m.name for m in tar.getmembers() if m.isfile() or m.issym()]
        tar.extractall(path=ws, filter="tar")

env = os.environ.copy()
env["GIT_DIR"] = git_dir
env["GIT_WORK_TREE"] = ws
# Discard any staged but unacknowledged pull; never stage unrelated guest paths.
subprocess.run(["git", "read-tree", "HEAD"], env=env, check=True)
for paths, flags in [(deleted, ["--force-remove"]), (changed, ["--add"])]:
    if paths:
        subprocess.run(["git", "update-index", *flags, "-z", "--stdin"], env=env, cwd=ws,
                       input=b"".join(os.fsencode(p) + b"\0" for p in paths), check=True)
subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "host-push"], env=env, check=True)
print("OK")
"""

REMOTE_PULL_DELTA_PY = r"""
import base64, io, json, os, subprocess, sys, tarfile, tempfile

payload = json.loads(sys.stdin.read())
ws = payload["workspace_dir"]
git_dir = payload["git_dir"]

env = os.environ.copy()
env["GIT_DIR"] = git_dir
env["GIT_WORK_TREE"] = ws

subprocess.run(["git", "add", "-A"], env=env, check=True)
diff = subprocess.run(
    ["git", "diff", "--cached", "--name-status", "-z", "--no-renames", "HEAD"],
    env=env,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    check=True,
)
tokens = [t for t in diff.stdout.split(b"\0") if t]
changed = []
deleted = []
i = 0
while i + 1 < len(tokens):
    status = tokens[i].decode("utf-8", errors="replace")
    rel = tokens[i + 1].decode("utf-8", errors="surrogateescape")
    i += 2
    if status.startswith("D"):
        deleted.append(rel)
    else:
        changed.append(rel)

if payload.get("preview"):
    print(json.dumps({"changed": len(changed), "deleted": deleted}))
    sys.exit(0)
if not changed and not deleted:
    sys.stdout.write(json.dumps({"tar_b64": "", "deleted": [], "changed": 0}))
    sys.exit(0)

tar_b64 = ""
base = subprocess.check_output(["git", "rev-parse", "HEAD"], env=env, text=True).strip()
tree = subprocess.check_output(["git", "write-tree"], env=env, text=True).strip()
snapshot = subprocess.check_output(["git", "commit-tree", tree, "-p", base, "-m", "host-pull"],
                                   env=env, text=True).strip()
if changed:
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as staging:
        subprocess.run(["git", "checkout-index", "--prefix=" + staging + "/", "-z", "--stdin"],
                       cwd=ws, env=env, check=True,
                       input=b"".join(os.fsencode(p) + b"\0" for p in changed))
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for rel in changed:
                tar.add(os.path.join(staging, rel), arcname=rel, recursive=False)
    tar_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
sys.stdout.write(json.dumps({"tar_b64": tar_b64, "deleted": deleted, "changed": len(changed),
                             "ack": {"base": base, "snapshot": snapshot}}))
"""

REMOTE_ACK_PULL_PY = r"""
import json, os, subprocess, sys
payload = json.load(sys.stdin)
env = dict(os.environ, GIT_DIR=payload["git_dir"], GIT_WORK_TREE=payload["workspace_dir"])
subprocess.run(["git", "update-ref", "HEAD", payload["snapshot"], payload["base"]], env=env, check=True)
"""

REMOTE_EXEC_PY = r"""
import json, os, signal, subprocess, sys, time

payload = json.loads(sys.stdin.read())
command = payload["command"]
cwd = payload["cwd"]
pid_file = payload["pid_file"]
timeout_sec = payload.get("timeout_sec")
extra_env = payload.get("env") or {}

os.makedirs(cwd, exist_ok=True)
os.makedirs(os.path.dirname(pid_file), exist_ok=True)

env = os.environ.copy()
for k, v in extra_env.items():
    env[str(k)] = str(v)

proc = subprocess.Popen(
    ["/bin/bash", "-lc", command],
    cwd=cwd,
    env=env,
    stdin=subprocess.DEVNULL,
    start_new_session=True,
)
try:
    with open(pid_file, "w", encoding="utf-8") as f:
        f.write(str(proc.pid))
except OSError:
    pass

timed_out = False
try:
    rc = proc.wait(timeout=timeout_sec if timeout_sec and timeout_sec > 0 else None)
except subprocess.TimeoutExpired:
    timed_out = True
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    rc = proc.wait()
finally:
    try:
        os.unlink(pid_file)
    except OSError:
        pass

if timed_out:
    sys.stderr.write(f"\nCommand timed out after {timeout_sec}s\n")
    sys.stderr.flush()
    sys.exit(124)
if rc < 0:
    sys.exit(128 + (-rc))
sys.exit(rc)
"""

REMOTE_CANCEL_PY = r"""
import os, signal, sys, time

pid_file = sys.argv[1]
wait_for_pid = len(sys.argv) > 2 and sys.argv[2] == "1"

if wait_for_pid and not os.path.isfile(pid_file):
    wait_deadline = time.monotonic() + 0.5
    while time.monotonic() < wait_deadline and not os.path.isfile(pid_file):
        time.sleep(0.02)

if not os.path.isfile(pid_file):
    print("NOT_FOUND")
    sys.exit(0)
try:
    with open(pid_file, encoding="utf-8") as f:
        pgid = int(f.read().strip())
except Exception:
    print("BAD_PID")
    sys.exit(0)

try:
    os.killpg(pgid, signal.SIGTERM)
except ProcessLookupError:
    print("ALREADY_EXITED")
    sys.exit(0)

deadline = time.monotonic() + 1.0
while time.monotonic() < deadline:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        print("TERMINATED")
        sys.exit(0)
    time.sleep(0.05)

try:
    os.killpg(pgid, signal.SIGKILL)
except ProcessLookupError:
    pass
print("KILLED")
"""

REMOTE_FS_OP_PY = r"""
import base64, fnmatch, json, os, re, shutil, subprocess, sys

req = json.loads(sys.stdin.read())
op = req["op"]

def respond(data):
    sys.stdout.write(json.dumps({"ok": True, "data": data}))
    sys.exit(0)

def fail(msg):
    sys.stdout.write(json.dumps({"ok": False, "error": msg}))
    sys.exit(0)

try:
    if op == "read":
        p = req["path"]
        with open(p, "rb") as f:
            raw = f.read()
        respond({"contentB64": base64.b64encode(raw).decode("ascii")})

    elif op == "access":
        p = req["path"]
        mode_str = str(req.get("mode") or "")
        writable = bool(req.get("writable", False)) or ("w" in mode_str)
        mode = os.R_OK | (os.W_OK if writable else 0)
        if not os.path.exists(p):
            fail(f"ENOENT: no such file or directory, access '{p}'")
        if not os.access(p, mode):
            fail(f"EACCES: permission denied, access '{p}'")
        respond({"ok": True})

    elif op == "detect_mime":
        p = req["path"]
        with open(p, "rb") as f:
            head = f.read(16)
        mime = None
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif head.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif head.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            mime = "image/webp"
        respond({"mimeType": mime})

    elif op == "write":
        p = req["path"]
        raw = base64.b64decode(req.get("contentB64") or "")
        parent = os.path.dirname(p)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{p}.pi-tmp-{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, p)
        respond({"ok": True})

    elif op == "mkdir":
        os.makedirs(req["path"], exist_ok=True)
        respond({"ok": True})

    elif op == "ls":
        p = req["path"]
        if not os.path.exists(p):
            respond({"exists": False, "isDirectory": False, "entries": []})
        is_dir = os.path.isdir(p)
        entries = os.listdir(p) if is_dir else []
        respond({"exists": True, "isDirectory": is_dir, "entries": entries})

    elif op == "find":
        search_path = req["searchPath"]
        pattern = req.get("pattern") or "*"
        limit = int(req.get("limit") or 1000)
        ignore = req.get("ignore") or []
        if not os.path.exists(search_path):
            respond({"exists": False, "results": []})

        results = []
        fd_bin = shutil.which("fdfind") or shutil.which("fd")
        if fd_bin:
            cmd = [fd_bin, "--glob", "--color=never", "--hidden", "--max-results", str(limit)]
            cmd.extend(["--exclude", ".git", "--exclude", "node_modules"])
            for ig in ignore:
                cmd.extend(["--exclude", str(ig)])
            cmd.extend([pattern, search_path])
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                rel = os.path.relpath(line, search_path).replace(os.sep, "/")
                if rel != ".":
                    results.append(rel)
        else:
            rg_bin = shutil.which("rg")
            if rg_bin:
                cmd = [rg_bin, "--files", "--hidden", "--glob", "!.git", "--glob", "!node_modules", "--glob", pattern, search_path]
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    rel = os.path.relpath(line, search_path).replace(os.sep, "/")
                    results.append(rel)
                    if len(results) >= limit:
                        break
            else:
                for root, dirs, files in os.walk(search_path):
                    dirs[:] = [d for d in dirs if d not in {".git", "node_modules"}]
                    for name in files:
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, search_path).replace(os.sep, "/")
                        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern):
                            results.append(rel)
                            if len(results) >= limit:
                                break
                    if len(results) >= limit:
                        break

        respond({"exists": True, "results": results[:limit]})

    elif op == "grep":
        search_path = req["searchPath"]
        pattern = req["pattern"]
        glob_pat = req.get("glob")
        ignore_case = bool(req.get("ignoreCase", False))
        literal = bool(req.get("literal", False))
        context = int(req.get("context") or 0)
        limit = max(1, int(req.get("limit") or 100))
        max_line_len = int(req.get("maxLineLength") or 500)

        if not os.path.exists(search_path):
            fail(f"Path not found: {search_path}")

        is_dir = os.path.isdir(search_path)

        def fmt_path(p):
            if not is_dir:
                return os.path.basename(p)
            return os.path.relpath(p, search_path).replace(os.sep, "/")

        rg_bin = shutil.which("rg")
        output_lines = []
        match_count = 0
        match_limit_reached = False
        lines_truncated = False

        if rg_bin:
            cmd = [
                rg_bin,
                "--no-config",
                "--json",
                "--line-number",
                "--color=never",
                "--hidden",
                "--glob",
                "!.git",
            ]
            if ignore_case:
                cmd.append("--ignore-case")
            if literal:
                cmd.append("--fixed-strings")
            if glob_pat:
                cmd.extend(["--glob", str(glob_pat)])
            if context > 0:
                cmd.extend(["-C", str(context)])
            cmd.extend(["--", pattern, search_path])

            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            if proc.returncode not in (0, 1):
                fail(proc.stderr.strip() or f"rg exited with code {proc.returncode}")

            for raw_line in proc.stdout.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    ev = json.loads(raw_line)
                except Exception:
                    continue
                etype = ev.get("type")
                if etype not in ("match", "context"):
                    continue
                data = ev.get("data") or {}
                path_text = (data.get("path") or {}).get("text")
                line_num = data.get("line_number")
                line_text = (data.get("lines") or {}).get("text", "")
                if path_text is None or line_num is None:
                    continue
                line_text = line_text.rstrip("\r\n")
                if len(line_text) > max_line_len:
                    line_text = line_text[:max_line_len] + "... [truncated]"
                    lines_truncated = True
                rel = fmt_path(path_text)
                if etype == "match":
                    if match_count >= limit:
                        match_limit_reached = True
                        break
                    match_count += 1
                    output_lines.append(f"{rel}:{line_num}: {line_text}")
                else:
                    if match_count < limit:
                        output_lines.append(f"{rel}-{line_num}- {line_text}")
        else:
            flags = re.IGNORECASE if ignore_case else 0
            compiled = re.compile(re.escape(pattern) if literal else pattern, flags)
            candidate_files = []
            if is_dir:
                for root, dirs, files in os.walk(search_path):
                    dirs[:] = sorted(d for d in dirs if d != ".git")
                    for name in sorted(files):
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, search_path).replace(os.sep, "/")
                        if glob_pat and not (fnmatch.fnmatch(rel, glob_pat) or fnmatch.fnmatch(name, glob_pat)):
                            continue
                        candidate_files.append(full)
            else:
                candidate_files.append(search_path)

            for filepath in candidate_files:
                try:
                    with open(filepath, encoding="utf-8", errors="replace") as f:
                        file_lines = f.read().splitlines()
                except OSError:
                    continue
                rel = fmt_path(filepath)
                for idx, line_text in enumerate(file_lines, start=1):
                    if compiled.search(line_text):
                        if match_count >= limit:
                            match_limit_reached = True
                            break
                        match_count += 1
                        trimmed = line_text
                        if len(trimmed) > max_line_len:
                            trimmed = trimmed[:max_line_len] + "... [truncated]"
                            lines_truncated = True
                        output_lines.append(f"{rel}:{idx}: {trimmed}")
                if match_limit_reached:
                    break

        respond({
            "lines": output_lines,
            "output": "\n".join(output_lines),
            "matchCount": match_count,
            "matchLimitReached": match_limit_reached,
            "matchLimit": limit if match_limit_reached else None,
            "linesTruncated": lines_truncated,
        })

    else:
        fail(f"Unknown fs_op: {op}")
except Exception as exc:
    fail(str(exc))
"""


def log(msg: str) -> None:
    sys.stderr.write(f"[pi-modal-bridge] {msg}\n")
    sys.stderr.flush()


# ---------- Backends ----------


class BaseBackend:
    workspace_dir: str
    tmp_dir: str
    sandbox_id: str | None

    def start(self, snapshot_image_id: str | None = None) -> str:
        raise NotImplementedError

    def get_tunnels(self, ports: list[int]) -> dict[str, str]:
        return {}

    def resolve_path(self, guest_path: str) -> str:
        return guest_path

    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    def exec_bash_stream(
        self,
        req_id: str,
        command: str,
        guest_cwd: str,
        timeout_sec: int | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> int:
        raise NotImplementedError

    def cancel_exec(self, target_id: str, wait_for_pid: bool = False) -> str:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", target_id)
        pid_file = f"{self.tmp_dir}/pi-exec-{safe_id}.pid"
        rc, out, _err = self.run_exec(
            ["python3", "-c", REMOTE_CANCEL_PY, pid_file, "1" if wait_for_pid else "0"],
            timeout=10,
        )
        return out.decode("utf-8", errors="replace").strip() or f"rc={rc}"

    def snapshot_and_terminate(self) -> str:
        raise NotImplementedError

    def terminate(self) -> None:
        raise NotImplementedError

    def cleanup_snapshot(self, snapshot_image_id: str | None) -> None:
        pass


class ModalContainerBackend(BaseBackend):
    def __init__(self, pi_version: str, config: dict[str, Any]) -> None:
        self.pi_version = pi_version
        self.config = config
        self.workspace_dir = "/workspace"
        self.tmp_dir = "/tmp"
        self.sandbox_id: str | None = None
        self.sb: Any = None

    def start(self, snapshot_image_id: str | None = None) -> str:
        if not has_modal_auth():
            raise RuntimeError("Modal is not authenticated yet. Run: modal setup")
        import modal

        app_name = os.environ.get("PI_MODAL_APP", "pi-modal-worker")
        cpu = float(self.config.get("cpu") or 4)
        memory = int(self.config.get("memoryMb") or 8192)
        timeout = int(self.config.get("sandboxTimeoutSec") or 3600)
        gpu = self.config.get("gpu") or None
        ports = normalize_ports(self.config.get("ports"))
        resolved_volumes = resolve_volumes(modal, self.config.get("volumes"))

        app = modal.App.lookup(app_name, create_if_missing=True)
        if snapshot_image_id:
            log(f"resuming Modal sandbox from snapshot {snapshot_image_id}")
            image = modal.Image.from_id(snapshot_image_id)
        else:
            spec = ImageSpec.from_dict(self.config.get("image"), pi_version=self.pi_version)
            log(
                f"creating Modal sandbox (app={app_name}, cpu={cpu}, memory={memory}MiB,"
                f" gpu={gpu or 'none'}, ports={ports}, pi={spec.pi_version})"
            )
            image = build_modal_image(modal, spec)

        create_kwargs: dict[str, Any] = {
            "app": app,
            "image": image,
            "cpu": cpu,
            "memory": memory,
            "timeout": timeout,
        }
        if gpu:
            create_kwargs["gpu"] = gpu
        if ports:
            create_kwargs["encrypted_ports"] = ports
        if resolved_volumes:
            create_kwargs["volumes"] = resolved_volumes

        self.sb = modal.Sandbox.create(**create_kwargs)
        self.sandbox_id = str(getattr(self.sb, "object_id", None) or id(self.sb))
        return self.sandbox_id

    def get_tunnels(self, ports: list[int]) -> dict[str, str]:
        if self.sb is None or not ports:
            return {}
        raw_tunnels = self.sb.tunnels(timeout=30)
        return {str(port): tunnel.url for port, tunnel in raw_tunnels.items()}

    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        if self.sb is None:
            raise RuntimeError("Modal sandbox is not running")
        exec_kwargs: dict[str, Any] = {"text": False}
        if workdir is not None:
            exec_kwargs["workdir"] = workdir
        if timeout is not None:
            exec_kwargs["timeout"] = timeout
        proc = self.sb.exec(*argv, **exec_kwargs)
        if stdin_bytes is not None:
            for offset in range(0, len(stdin_bytes), STDIN_CHUNK_BYTES):
                proc.stdin.write(stdin_bytes[offset : offset + STDIN_CHUNK_BYTES])
                proc.stdin.drain()
            proc.stdin.write_eof()
            proc.stdin.drain()
        out = to_bytes(proc.stdout.read())
        err = to_bytes(proc.stderr.read())
        rc = proc.wait()
        return int(rc), out, err

    def exec_bash_stream(
        self,
        req_id: str,
        command: str,
        guest_cwd: str,
        timeout_sec: int | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> int:
        if self.sb is None:
            raise RuntimeError("Modal sandbox is not running")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", req_id)
        payload = json.dumps(
            {
                "command": command,
                "cwd": guest_cwd,
                "pid_file": f"{self.tmp_dir}/pi-exec-{safe_id}.pid",
                "timeout_sec": timeout_sec,
                "env": extra_env,
            }
        ).encode("utf-8")

        exec_timeout = (int(timeout_sec) + 30) if timeout_sec and timeout_sec > 0 else None
        exec_kwargs: dict[str, Any] = {"text": False}
        if exec_timeout is not None:
            exec_kwargs["timeout"] = exec_timeout
        proc = self.sb.exec("python3", "-u", "-c", REMOTE_EXEC_PY, **exec_kwargs)
        for offset in range(0, len(payload), STDIN_CHUNK_BYTES):
            proc.stdin.write(payload[offset : offset + STDIN_CHUNK_BYTES])
            proc.stdin.drain()
        proc.stdin.write_eof()
        proc.stdin.drain()

        def pump(stream_name: str, reader: Any) -> None:
            try:
                for chunk in reader:
                    raw = to_bytes(chunk)
                    if raw:
                        on_chunk(stream_name, raw)
            except Exception as exc:  # noqa: BLE001 — Modal stream reader can raise SDK/gRPC errors
                log(f"stream read error ({stream_name}): {exc}")

        t_out = threading.Thread(target=pump, args=("stdout", proc.stdout), daemon=True)
        t_err = threading.Thread(target=pump, args=("stderr", proc.stderr), daemon=True)
        t_out.start()
        t_err.start()
        rc = proc.wait()
        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        return int(rc)

    def snapshot_and_terminate(self) -> str:
        if self.sb is None:
            raise RuntimeError("Modal sandbox is not running")
        img = self.sb.snapshot_filesystem()
        snap_id = str(img.object_id)
        self.terminate()
        return snap_id

    def terminate(self) -> None:
        sb = self.sb
        self.sb = None
        self.sandbox_id = None
        if sb is not None:
            try:
                sb.terminate()
            except Exception as exc:  # noqa: BLE001 — best-effort Modal cleanup
                log(f"warning: sandbox terminate failed: {exc}")


class LocalExecBackend(BaseBackend):
    """Isolated local subprocess backend with snapshot, mock tunnels, and mock volumes."""

    _global_counter: int = 0
    _counter_lock = threading.Lock()

    def __init__(self, config: dict[str, Any], mock_volumes_root: Path) -> None:
        self.config = config
        self._mock_volumes_root = mock_volumes_root
        self._root: Path | None = None
        self.workspace_dir = ""
        self.tmp_dir = ""
        self.home_dir = ""
        self.sandbox_id: str | None = None
        self._volume_mounts: dict[str, str] = {}

    def _sync_volume_mounts(self) -> None:
        volumes = normalize_volume_map(self.config.get("volumes"))
        mounts: dict[str, str] = {}
        for mount_path, vol_name in volumes.items():
            vol_dir = self._mock_volumes_root / vol_name
            vol_dir.mkdir(parents=True, exist_ok=True)
            mounts[mount_path] = str(vol_dir)
        self._volume_mounts = mounts

    def start(self, snapshot_image_id: str | None = None) -> str:
        with LocalExecBackend._counter_lock:
            LocalExecBackend._global_counter += 1
            instance_num = LocalExecBackend._global_counter
        self._root = Path(tempfile.mkdtemp(prefix="pi-modal-bridge-local-"))
        self.workspace_dir = str(self._root / "workspace")
        self.tmp_dir = str(self._root / "tmp")
        self.home_dir = str(self._root / "home")
        if snapshot_image_id and snapshot_image_id.startswith("snap:"):
            snap_path = Path(snapshot_image_id[5:])
            if not snap_path.is_file():
                raise RuntimeError(f"Local snapshot missing: {snap_path}")
            with tarfile.open(snap_path, mode="r:gz") as tar:
                tar.extractall(path=self._root, filter="tar")
        os.makedirs(self.workspace_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        os.makedirs(self.home_dir, exist_ok=True)
        self._sync_volume_mounts()
        self.sandbox_id = f"local-sb-{os.getpid()}-{instance_num}"
        return self.sandbox_id

    def get_tunnels(self, ports: list[int]) -> dict[str, str]:
        if self._root is None or not ports:
            return {}
        return {str(port): f"https://mock-{port}.modal.host" for port in ports}

    def resolve_path(self, guest_path: str) -> str:
        for mount_path in sorted(self._volume_mounts.keys(), key=len, reverse=True):
            host_dir = self._volume_mounts[mount_path]
            if guest_path == mount_path:
                return host_dir
            if guest_path.startswith(mount_path + "/"):
                return os.path.join(host_dir, guest_path[len(mount_path) + 1 :])
        if guest_path == "/workspace":
            return self.workspace_dir
        if guest_path.startswith("/workspace/"):
            return os.path.join(self.workspace_dir, guest_path[len("/workspace/") :])
        if guest_path == "/tmp":
            return self.tmp_dir
        if guest_path.startswith("/tmp/"):
            return os.path.join(self.tmp_dir, guest_path[len("/tmp/") :])
        return guest_path

    def _rewrite_command(self, command: str) -> str:
        mapping: dict[str, str] = {
            "/workspace": self.workspace_dir,
            "/tmp": self.tmp_dir,
        }
        mapping.update(self._volume_mounts)
        ordered = sorted(mapping.keys(), key=len, reverse=True)
        pattern = re.compile(
            r"(?<![A-Za-z0-9_./-])("
            + "|".join(re.escape(tok) for tok in ordered)
            + r")(?=/|\s|$|[\"';|&)>])"
        )

        def repl(match: re.Match[str]) -> str:
            return mapping[match.group(1)]

        return pattern.sub(repl, command)

    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        if self._root is None:
            raise RuntimeError("LocalExecBackend is not running")
        mapped_cwd = self.resolve_path(workdir) if workdir else self.workspace_dir
        env = os.environ.copy()
        env["HOME"] = self.home_dir
        env["TMPDIR"] = self.tmp_dir
        proc = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            cwd=mapped_cwd,
            env=env,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def exec_bash_stream(
        self,
        req_id: str,
        command: str,
        guest_cwd: str,
        timeout_sec: int | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> int:
        if self._root is None:
            raise RuntimeError("LocalExecBackend is not running")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", req_id)
        mapped_cwd = self.resolve_path(guest_cwd)
        mapped_env = dict(extra_env)
        image_cfg = self.config.get("image")
        if isinstance(image_cfg, dict) and isinstance(image_cfg.get("env"), dict):
            for k, v in image_cfg["env"].items():
                mapped_env.setdefault(str(k), str(v))
        mapped_env["HOME"] = self.home_dir
        mapped_env["TMPDIR"] = self.tmp_dir
        payload = json.dumps(
            {
                "command": self._rewrite_command(command),
                "cwd": mapped_cwd,
                "pid_file": f"{self.tmp_dir}/pi-exec-{safe_id}.pid",
                "timeout_sec": timeout_sec,
                "env": mapped_env,
            }
        ).encode("utf-8")

        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", REMOTE_EXEC_PY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=mapped_cwd,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(payload)
        proc.stdin.close()

        def pump(stream_name: str, pipe: Any) -> None:
            with contextlib.suppress(OSError, ValueError):
                while True:
                    chunk = pipe.read(4096)
                    if not chunk:
                        break
                    on_chunk(stream_name, chunk)

        t_out = threading.Thread(target=pump, args=("stdout", proc.stdout), daemon=True)
        t_err = threading.Thread(target=pump, args=("stderr", proc.stderr), daemon=True)
        t_out.start()
        t_err.start()
        rc = proc.wait()
        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        return int(rc)

    def snapshot_and_terminate(self) -> str:
        if self._root is None:
            raise RuntimeError("LocalExecBackend is not running")
        fd, snap_file = tempfile.mkstemp(prefix="pi-modal-bridge-snap-", suffix=".tar.gz")
        os.close(fd)
        with tarfile.open(snap_file, mode="w:gz") as tar:
            for item in os.listdir(self._root):
                tar.add(self._root / item, arcname=item)
        self.terminate()
        return f"snap:{snap_file}"

    def terminate(self) -> None:
        root = self._root
        self._root = None
        self.sandbox_id = None
        if root is not None and root.exists():
            shutil.rmtree(root, ignore_errors=True)

    def cleanup_snapshot(self, snapshot_image_id: str | None) -> None:
        if snapshot_image_id and snapshot_image_id.startswith("snap:"):
            snap_path = Path(snapshot_image_id[5:])
            try:
                if snap_path.is_file():
                    snap_path.unlink()
            except OSError:
                pass


# ---------- Bridge Daemon ----------


_CONFIG_KEYS = (
    "cpu",
    "memoryMb",
    "gpu",
    "sandboxTimeoutSec",
    "idleTimeoutSec",
    "maxArchiveMb",
    "syncDotEnv",
    "allowHomeDirSync",
    "image",
    "ports",
    "volumes",
)

_CONTAINER_SPEC_KEYS = (
    "cpu",
    "memoryMb",
    "gpu",
    "sandboxTimeoutSec",
    "image",
    "ports",
    "volumes",
)


def _normalize_gpu(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in {"off", "none", "null"}:
        return None
    return s


class ModalBridge:
    def __init__(self) -> None:
        self.agent_dir = resolve_pi_agent_dir()
        self.pi_version = detect_pi_version(self.agent_dir)
        self.backend_kind = os.environ.get("PI_MODAL_BACKEND", "modal").strip().lower()
        self.config: dict[str, Any] = {
            **DEFAULT_CONFIG,
            "ports": [],
            "volumes": {},
            "image": ImageSpec(pi_version=self.pi_version).to_dict(),
        }
        self.cwd = Path.cwd()
        self.mode = "off"

        self.lifecycle_lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.exec_lock = threading.Lock()

        self.state = "cold"
        self.activity: str | None = None
        self.tunnels: dict[str, str] = {}
        self.backend: BaseBackend | None = None
        self.snapshot_image_id: str | None = None
        self.seeded = False
        self.seeded_empty_home = False
        self.host_manifest: dict[str, tuple[int, int]] = {}
        self.active_ops = 0
        self.last_used = time.monotonic()
        self._running_execs: set[str] = set()
        self._cancelled_ids: set[str] = set()
        self._mock_volumes_root: Path | None = None
        self._shutdown = threading.Event()
        self._idle_wakeup = threading.Event()

        self._idle_thread = threading.Thread(target=self._idle_monitor_loop, daemon=True)
        self._idle_thread.start()

    def emit(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":")) + "\n"
        with self.write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _emit_state(self) -> None:
        self.emit(
            {
                "type": "event",
                "event": "state",
                "state": self.state,
                "activity": self.activity,
                "cpu": float(self.config.get("cpu") or 4),
                "memoryMb": int(self.config.get("memoryMb") or 8192),
                "gpu": self.config.get("gpu") or None,
                "ports": list(self.config.get("ports") or []),
                "volumes": dict(self.config.get("volumes") or {}),
                "tunnels": dict(self.tunnels),
                "sandboxId": self.backend.sandbox_id if self.backend else None,
                "snapshotImageId": self.snapshot_image_id,
            }
        )

    def _set_activity(self, activity: str | None) -> None:
        with self.lifecycle_lock:
            if self.activity != activity:
                self.activity = activity
                self._emit_state()

    def _ensure_mock_volumes_root(self) -> Path:
        if self._mock_volumes_root is None or not self._mock_volumes_root.exists():
            self._mock_volumes_root = Path(tempfile.mkdtemp(prefix="pi-modal-mock-vols-"))
        return self._mock_volumes_root

    def _cleanup_mock_volumes(self) -> None:
        root = self._mock_volumes_root
        self._mock_volumes_root = None
        if root is not None and root.exists():
            shutil.rmtree(root, ignore_errors=True)

    def _make_backend(self) -> BaseBackend:
        if self.backend_kind == "local-exec":
            return LocalExecBackend(self.config, self._ensure_mock_volumes_root())
        return ModalContainerBackend(self.pi_version, self.config)

    def _status_dict_locked(self) -> dict[str, Any]:
        allow_home = bool(self.config.get("allowHomeDirSync", False))
        return {
            "state": self.state,
            "mode": self.mode,
            "cwd": str(self.cwd),
            "unsafeRoot": is_unsafe_sync_root(self.cwd, allow_home),
            "backend": self.backend_kind,
            "sandboxId": self.backend.sandbox_id if self.backend else None,
            "snapshotImageId": self.snapshot_image_id,
            "seeded": self.seeded,
            "seededEmptyHome": self.seeded_empty_home,
            "cpu": float(self.config.get("cpu") or 4),
            "memoryMb": int(self.config.get("memoryMb") or 8192),
            "gpu": self.config.get("gpu") or None,
            "activeOps": self.active_ops,
            "idleTimeoutSec": self.config.get("idleTimeoutSec"),
            "ports": list(self.config.get("ports") or []),
            "volumes": dict(self.config.get("volumes") or {}),
            "tunnels": dict(self.tunnels),
            "activity": self.activity,
        }

    def _validate_config_patch(self, raw_patch: dict[str, Any]) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for key in _CONFIG_KEYS:
            if key not in raw_patch:
                continue
            val = raw_patch[key]
            if key == "cpu":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid cpu value: {val!r}")
                cpu_val = float(val)
                if cpu_val <= 0:
                    raise ValueError(f"cpu must be > 0, got {cpu_val}")
                validated["cpu"] = cpu_val
            elif key == "memoryMb":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid memoryMb value: {val!r}")
                mem_val = int(val)
                if mem_val < 128:
                    raise ValueError(f"memoryMb must be >= 128, got {mem_val}")
                validated["memoryMb"] = mem_val
            elif key == "gpu":
                validated["gpu"] = _normalize_gpu(val)
            elif key == "sandboxTimeoutSec":
                validated["sandboxTimeoutSec"] = int(val)
            elif key == "idleTimeoutSec":
                validated["idleTimeoutSec"] = float(val)
            elif key == "maxArchiveMb":
                validated["maxArchiveMb"] = int(val)
            elif key == "syncDotEnv":
                validated["syncDotEnv"] = bool(val)
            elif key == "allowHomeDirSync":
                validated["allowHomeDirSync"] = bool(val)
            elif key == "ports":
                validated["ports"] = normalize_ports(val)
            elif key == "volumes":
                validated["volumes"] = normalize_volume_map(val)
            elif key == "image":
                validated["image"] = ImageSpec.from_dict(val, pi_version=self.pi_version).to_dict()
        return validated

    def _idle_monitor_loop(self) -> None:
        while not self._shutdown.is_set():
            idle_sec = float(self.config.get("idleTimeoutSec") or 600)
            poll_interval = (
                0.25
                if idle_sec <= 5
                else (0.5 if idle_sec <= 10 else (2.0 if idle_sec <= 30 else 10.0))
            )
            self._idle_wakeup.wait(poll_interval)
            self._idle_wakeup.clear()
            if self._shutdown.is_set():
                break
            idle_sec = float(self.config.get("idleTimeoutSec") or 600)
            if idle_sec <= 0:
                continue
            with self.lifecycle_lock:
                if (
                    self.state == "running"
                    and self.active_ops == 0
                    and (time.monotonic() - self.last_used) >= idle_sec
                ):
                    try:
                        log(f"idle timeout ({idle_sec}s) reached; hibernating sandbox")
                        self._hibernate_locked()
                    except Exception as exc:  # noqa: BLE001 — idle thread must stay alive
                        log(f"idle hibernate failed: {exc}")

    def _hibernate_locked(self) -> dict[str, Any]:
        if self.state != "running" or self.backend is None:
            return self._status_dict_locked()
        old_snap = self.snapshot_image_id
        self.state = "hibernating"
        self.activity = "hibernating"
        self._emit_state()
        try:
            snap_id = self.backend.snapshot_and_terminate()
        except Exception:
            self.state = "running" if self.backend and self.backend.sandbox_id else "cold"
            self.activity = None
            self._emit_state()
            raise
        if old_snap and old_snap != snap_id:
            self.backend.cleanup_snapshot(old_snap)
        self.snapshot_image_id = snap_id
        self.tunnels = {}
        self.state = "hibernated"
        self.activity = None
        self._emit_state()
        return self._status_dict_locked()

    def _stop_locked(self) -> dict[str, Any]:
        backend = self.backend
        old_snap = self.snapshot_image_id
        if backend is not None:
            backend.terminate()
            backend.cleanup_snapshot(old_snap)
        self._cleanup_mock_volumes()
        self.backend = None
        self.snapshot_image_id = None
        self.seeded = False
        self.seeded_empty_home = False
        self.host_manifest = {}
        self.tunnels = {}
        self.activity = None
        self.state = "cold"
        self._emit_state()
        return self._status_dict_locked()

    def _ensure_running_and_acquire(
        self, require_safe_sync: bool
    ) -> tuple[BaseBackend, str | None]:
        warning: str | None = None
        with self.lifecycle_lock:
            allow_home = bool(self.config.get("allowHomeDirSync", False))
            unsafe_root = is_unsafe_sync_root(self.cwd, allow_home)
            if require_safe_sync and unsafe_root:
                raise RuntimeError(
                    f"Refusing to sync home/root directory ({self.cwd.resolve()}) with Modal. "
                    "Open pi inside a project directory, or use '/modal full' for an isolated empty cloud /workspace."
                )

            if self.state == "running" and self.backend is not None:
                self.active_ops += 1
                self.last_used = time.monotonic()
                return self.backend, None

            self.state = "starting"
            self.activity = "booting sandbox"
            self._emit_state()
            try:
                if self.backend is None:
                    self.backend = self._make_backend()
                resuming = self.snapshot_image_id is not None
                self.backend.start(snapshot_image_id=self.snapshot_image_id)
                if not resuming and not self.seeded:
                    self.activity = "pushing delta"
                    self._emit_state()
                    warning = self._seed_workspace_locked(self.backend, unsafe_root)
                    self.seeded = True
                ports = list(self.config.get("ports") or [])
                self.tunnels = self.backend.get_tunnels(ports)
                self.state = "running"
                self.activity = None
                self.active_ops += 1
                self.last_used = time.monotonic()
                self._emit_state()
                return self.backend, warning
            except Exception:
                if self.backend is not None:
                    self.backend.terminate()
                self.tunnels = {}
                self.activity = None
                self.state = "hibernated" if self.snapshot_image_id else "cold"
                self._emit_state()
                raise

    def _release_op(self) -> None:
        with self.lifecycle_lock:
            self.active_ops = max(0, self.active_ops - 1)
            self.last_used = time.monotonic()
            if self.active_ops == 0 and self.activity is not None:
                self.activity = None
                self._emit_state()

    def _seed_workspace_locked(self, backend: BaseBackend, unsafe_root: bool) -> str | None:
        sync_dotenv = bool(self.config.get("syncDotEnv", False))
        max_mb = int(self.config.get("maxArchiveMb") or DEFAULT_MAX_ARCHIVE_MB)
        warning: str | None = None

        if unsafe_root:
            tar_bytes = b""
            self.host_manifest = {}
            self.seeded_empty_home = True
            warning = "Skipped seeding $HOME; initialized clean /workspace on Modal."
        else:
            manifest = snapshot_host_manifest(self.cwd, sync_dot_env=sync_dotenv)
            tar_bytes, _count = build_tar_gz_for_files(
                self.cwd, sorted(manifest.keys()), max_mb=max_mb
            )
            self.host_manifest = manifest
            self.seeded_empty_home = False

        has_gitignore = (not unsafe_root) and (self.cwd / ".gitignore").is_file()
        extra_excludes = [] if has_gitignore else sorted(EXCLUDED_WALK_DIRS)
        payload = json.dumps(
            {
                "workspace_dir": backend.workspace_dir,
                "git_dir": f"{backend.tmp_dir}/pi-sync-git",
                "tar_b64": base64.b64encode(tar_bytes).decode("ascii") if tar_bytes else "",
                "extra_excludes": extra_excludes,
            }
        ).encode("utf-8")

        rc, _out, err = backend.run_exec(
            ["python3", "-c", REMOTE_INIT_SYNC_PY], stdin_bytes=payload, timeout=180
        )
        if rc != 0:
            raise RuntimeError(
                f"Failed to seed Modal /workspace: {err.decode('utf-8', errors='replace').strip()}"
            )
        return warning

    def _push_host_delta(self, backend: BaseBackend) -> tuple[int, int]:
        allow_home = bool(self.config.get("allowHomeDirSync", False))
        if is_unsafe_sync_root(self.cwd, allow_home):
            raise RuntimeError(
                f"Refusing to sync home/root directory ({self.cwd.resolve()}) with Modal. "
                "Open pi inside a project directory, or use '/modal full' for an isolated empty cloud /workspace."
            )
        sync_dotenv = bool(self.config.get("syncDotEnv", False))
        max_mb = int(self.config.get("maxArchiveMb") or DEFAULT_MAX_ARCHIVE_MB)

        with self.sync_lock:
            current = snapshot_host_manifest(self.cwd, sync_dot_env=sync_dotenv)
            changed = [rel for rel, sig in current.items() if self.host_manifest.get(rel) != sig]
            deleted = [rel for rel in self.host_manifest if rel not in current]
            if not changed and not deleted:
                return 0, 0

            self._set_activity("pushing delta")
            tar_bytes, packed = build_tar_gz_for_files(self.cwd, sorted(changed), max_mb=max_mb)
            payload = json.dumps(
                {
                    "workspace_dir": backend.workspace_dir,
                    "git_dir": f"{backend.tmp_dir}/pi-sync-git",
                    "tar_b64": base64.b64encode(tar_bytes).decode("ascii") if tar_bytes else "",
                    "deleted": deleted,
                }
            ).encode("utf-8")
            rc, _out, err = backend.run_exec(
                ["python3", "-c", REMOTE_PUSH_DELTA_PY], stdin_bytes=payload, timeout=180
            )
            if rc != 0:
                raise RuntimeError(
                    f"Failed to push workspace delta: {err.decode('utf-8', errors='replace').strip()}"
                )
            self.host_manifest = current
            return packed, len(deleted)

    def _pull_remote_delta(self, backend: BaseBackend) -> tuple[int, int]:
        allow_home = bool(self.config.get("allowHomeDirSync", False))
        if is_unsafe_sync_root(self.cwd, allow_home):
            raise RuntimeError(
                f"Refusing to pull into home/root directory ({self.cwd.resolve()}). "
                "Open pi inside a project directory before pulling."
            )
        sync_dotenv = bool(self.config.get("syncDotEnv", False))

        with self.sync_lock:
            self._set_activity("pulling delta")
            payload = json.dumps(
                {
                    "workspace_dir": backend.workspace_dir,
                    "git_dir": f"{backend.tmp_dir}/pi-sync-git",
                }
            ).encode("utf-8")
            rc, out, err = backend.run_exec(
                ["python3", "-c", REMOTE_PULL_DELTA_PY], stdin_bytes=payload, timeout=180
            )
            if rc != 0:
                raise RuntimeError(
                    f"Failed to pull remote delta: {err.decode('utf-8', errors='replace').strip()}"
                )
            data = json.loads(out.decode("utf-8", errors="replace") or "{}")
            tar_b64 = data.get("tar_b64") or ""
            deleted_paths = data.get("deleted") or []
            if not tar_b64 and not deleted_paths:
                return 0, 0
            tar_bytes = base64.b64decode(tar_b64) if tar_b64 else b""
            changed_list, deleted_list = apply_sync_back(
                self.cwd,
                tar_bytes,
                deleted_paths,
                sync_dot_env=sync_dotenv,
            )
            for rel in deleted_list:
                self.host_manifest.pop(rel, None)
            for rel in changed_list:
                full = self.cwd / rel
                try:
                    st = os.lstat(full)
                    self.host_manifest[rel] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    self.host_manifest.pop(rel, None)
            ack = {
                **data["ack"],
                "workspace_dir": backend.workspace_dir,
                "git_dir": f"{backend.tmp_dir}/pi-sync-git",
            }
            rc, _, err = backend.run_exec(
                ["python3", "-c", REMOTE_ACK_PULL_PY],
                stdin_bytes=json.dumps(ack).encode(),
                timeout=180,
            )
            if rc != 0:
                raise RuntimeError(
                    f"Failed to acknowledge remote delta: {err.decode(errors='replace').strip()}"
                )
            return len(changed_list), len(deleted_list)

    # ---------- RPC handlers ----------

    def handle_configure(self, params: dict[str, Any]) -> dict[str, Any]:
        # Accept both nested params["config"] and flat top-level config fields.
        merged_patch: dict[str, Any] = {}
        nested = params.get("config")
        if isinstance(nested, dict):
            merged_patch.update(nested)
        for key in _CONFIG_KEYS:
            if key in params:
                merged_patch[key] = params[key]
        validated = self._validate_config_patch(merged_patch)

        with self.lifecycle_lock:
            new_cwd_raw = params.get("cwd")
            if new_cwd_raw:
                new_cwd = Path(str(new_cwd_raw)).expanduser().resolve()
                if new_cwd != self.cwd.resolve() and self.state != "cold":
                    self._stop_locked()
                self.cwd = new_cwd
            if params.get("mode"):
                self.mode = str(params["mode"])
            prev_specs = (
                self.config.get("cpu"),
                self.config.get("memoryMb"),
                self.config.get("gpu"),
            )
            self.config.update(validated)
            next_specs = (
                self.config.get("cpu"),
                self.config.get("memoryMb"),
                self.config.get("gpu"),
            )
            if next_specs != prev_specs:
                self._emit_state()
            self._idle_wakeup.set()
            return self._status_dict_locked()

    def handle_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        with self.lifecycle_lock:
            return self._status_dict_locked()

    def handle_reconfigure(self, params: dict[str, Any]) -> dict[str, Any]:
        validated = self._validate_config_patch(params)

        with self.lifecycle_lock:
            if self.state == "running" and self.active_ops > 0:
                raise RuntimeError("Cannot reconfigure while commands are running")

            container_changed = any(
                key in validated and validated[key] != self.config.get(key)
                for key in _CONTAINER_SPEC_KEYS
            )
            self.config.update(validated)
            self._idle_wakeup.set()

            if self.state != "running" or self.backend is None:
                self._emit_state()
                return {**self._status_dict_locked(), "hotSwapped": False}

            if not container_changed:
                return {**self._status_dict_locked(), "hotSwapped": False}

            old_snap = self.snapshot_image_id
            self.activity = "hot-swapping sandbox"
            self._emit_state()

            try:
                snap_id = self.backend.snapshot_and_terminate()
            except Exception:
                self.state = "running" if self.backend and self.backend.sandbox_id else "cold"
                self.activity = None
                self._emit_state()
                raise

            if old_snap and old_snap != snap_id:
                self.backend.cleanup_snapshot(old_snap)
            self.snapshot_image_id = snap_id
            self.tunnels = {}

            try:
                self.backend = self._make_backend()
                self.backend.start(snapshot_image_id=snap_id)
                ports = list(self.config.get("ports") or [])
                self.tunnels = self.backend.get_tunnels(ports)
                self.state = "running"
                self.activity = None
                self.last_used = time.monotonic()
                self._emit_state()
                return {**self._status_dict_locked(), "hotSwapped": True}
            except Exception:
                if self.backend is not None:
                    self.backend.terminate()
                self.tunnels = {}
                self.activity = None
                self.state = "hibernated"
                self._emit_state()
                raise

    def handle_tunnel_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        with self.lifecycle_lock:
            ports = list(self.config.get("ports") or [])
            if self.state == "running" and self.backend is not None:
                refreshed = self.backend.get_tunnels(ports)
                if refreshed != self.tunnels:
                    self.tunnels = refreshed
                    self._emit_state()
            else:
                self.tunnels = {}
            return {
                "ports": ports,
                "tunnels": dict(self.tunnels),
            }

    def handle_exec_bash(self, req_id: str, params: dict[str, Any]) -> dict[str, Any]:
        command = str(params.get("command") or "")
        guest_cwd = str(params.get("cwd") or params.get("guestCwd") or "/workspace")
        timeout_sec = params.get("timeoutSec")
        if timeout_sec is not None:
            timeout_sec = int(timeout_sec)
        sync_push = (
            bool(params["syncPush"])
            if "syncPush" in params
            else bool(params.get("syncBefore", False))
        )
        sync_pull = (
            bool(params["syncPull"])
            if "syncPull" in params
            else bool(params.get("syncAfter", False))
        )
        extra_env = sanitize_exec_env(params.get("env"))

        backend, warning = self._ensure_running_and_acquire(
            require_safe_sync=sync_push or sync_pull
        )
        pushed = 0
        pushed_deleted = 0
        pulled = 0
        pulled_deleted = 0
        cancelled = False
        try:
            if sync_push:
                pushed, pushed_deleted = self._push_host_delta(backend)

            self._set_activity("running bash")
            with self.exec_lock:
                self._running_execs.add(req_id)

            def on_chunk(stream_name: str, chunk: bytes) -> None:
                self.emit(
                    {
                        "type": "event",
                        "id": req_id,
                        "event": "output",
                        "stream": stream_name,
                        "data": chunk.decode("utf-8", errors="replace"),
                        "dataB64": base64.b64encode(chunk).decode("ascii"),
                    }
                )

            try:
                exit_code = backend.exec_bash_stream(
                    req_id=req_id,
                    command=command,
                    guest_cwd=guest_cwd,
                    timeout_sec=timeout_sec,
                    extra_env=extra_env,
                    on_chunk=on_chunk,
                )
            finally:
                with self.exec_lock:
                    self._running_execs.discard(req_id)
                    cancelled = req_id in self._cancelled_ids
                    self._cancelled_ids.discard(req_id)
        finally:
            try:
                if sync_pull:
                    pulled, pulled_deleted = self._pull_remote_delta(backend)
            finally:
                self._release_op()

        warnings_list = [warning] if warning else []
        return {
            "exitCode": exit_code,
            "cancelled": cancelled,
            "pushedChanges": pushed + pushed_deleted,
            "pulledChanges": pulled + pulled_deleted,
            "pushed": pushed,
            "pushedDeleted": pushed_deleted,
            "pulled": pulled,
            "deleted": pulled_deleted,
            "warnings": warnings_list,
            "warning": warning,
        }

    def handle_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        target_id = str(params.get("targetId") or "")
        if not target_id:
            return {"cancelled": False, "status": "missing_target"}
        with self.exec_lock:
            is_active = target_id in self._running_execs
            if is_active:
                self._cancelled_ids.add(target_id)
        with self.lifecycle_lock:
            backend = self.backend if self.state == "running" else None
        if backend is None:
            return {"cancelled": False, "status": "not_running"}
        status = backend.cancel_exec(target_id, wait_for_pid=is_active)
        cancelled = status in {"TERMINATED", "KILLED"}
        if cancelled:
            with self.exec_lock:
                self._cancelled_ids.add(target_id)
        return {"cancelled": cancelled, "status": status}

    def handle_sync_push(self, _params: dict[str, Any]) -> dict[str, Any]:
        backend, warning = self._ensure_running_and_acquire(require_safe_sync=True)
        try:
            pushed, deleted = self._push_host_delta(backend)
            return {
                "pushed": pushed,
                "deleted": deleted,
                "changes": pushed + deleted,
                "pushedChanges": pushed + deleted,
                "warning": warning,
                "warnings": [warning] if warning else [],
            }
        finally:
            self._release_op()

    def handle_review(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.state == "cold":
            return {"changes": 0}
        backend, _ = self._ensure_running_and_acquire(require_safe_sync=True)
        try:
            with self.sync_lock:
                git_dir = f"{backend.tmp_dir}/pi-sync-git"
                preview = not params.get("save")
                payload = {
                    "workspace_dir": backend.workspace_dir,
                    "git_dir": git_dir,
                    "preview": preview,
                }
                rc, out, err = backend.run_exec(
                    ["python3", "-c", REMOTE_PULL_DELTA_PY],
                    stdin_bytes=json.dumps(payload).encode(),
                    timeout=180,
                )
                if rc:
                    raise RuntimeError(err.decode(errors="replace"))
                data = json.loads(out)
                count = data["changed"] + len(data["deleted"])
                result: dict[str, Any] = {"changes": count}
                if count and not preview:
                    rc, baseline, err = backend.run_exec(
                        [
                            "git",
                            f"--git-dir={git_dir}",
                            "archive",
                            "--format=tar.gz",
                            data["ack"]["base"],
                        ],
                        timeout=180,
                    )
                    if rc:
                        raise RuntimeError(err.decode(errors="replace"))
                    bundle = save_bundle(
                        self.agent_dir,
                        self.cwd,
                        baseline,
                        base64.b64decode(data["tar_b64"]),
                        data["deleted"],
                        bool(self.config.get("syncDotEnv")),
                    )
                    result["bundle"] = str(bundle)
                return result
        finally:
            self._release_op()

    def handle_sync_pull(self, _params: dict[str, Any]) -> dict[str, Any]:
        backend, warning = self._ensure_running_and_acquire(require_safe_sync=True)
        try:
            pulled, deleted = self._pull_remote_delta(backend)
            return {
                "pulled": pulled,
                "deleted": deleted,
                "changes": pulled + deleted,
                "pulledChanges": pulled + deleted,
                "warning": warning,
                "warnings": [warning] if warning else [],
            }
        finally:
            self._release_op()

    def handle_fs_op(self, params: dict[str, Any]) -> dict[str, Any]:
        backend, warning = self._ensure_running_and_acquire(require_safe_sync=False)
        try:
            mapped = dict(params)
            if "path" in mapped and isinstance(mapped["path"], str):
                mapped["path"] = backend.resolve_path(mapped["path"])
            if "searchPath" in mapped and isinstance(mapped["searchPath"], str):
                mapped["searchPath"] = backend.resolve_path(mapped["searchPath"])
            payload = json.dumps(mapped).encode("utf-8")
            rc, out, err = backend.run_exec(
                ["python3", "-c", REMOTE_FS_OP_PY], stdin_bytes=payload, timeout=120
            )
            if rc != 0:
                raise RuntimeError(
                    err.decode("utf-8", errors="replace").strip() or f"fs_op exited {rc}"
                )
            resp = json.loads(out.decode("utf-8", errors="replace") or "{}")
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error") or "fs_op failed")
            data = resp.get("data") or {}
            if warning and isinstance(data, dict):
                data["warning"] = warning
            return data
        finally:
            self._release_op()

    def handle_hibernate(self, _params: dict[str, Any]) -> dict[str, Any]:
        with self.lifecycle_lock:
            if self.active_ops > 0:
                raise RuntimeError("Cannot hibernate while commands are running")
            return self._hibernate_locked()

    def handle_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        should_pull = bool(params.get("pull", False))
        pulled = 0
        pulled_deleted = 0
        if should_pull:
            with self.lifecycle_lock:
                can_pull = self.state in {"running", "hibernated"}
            if can_pull:
                backend, _warning = self._ensure_running_and_acquire(require_safe_sync=True)
                try:
                    pulled, pulled_deleted = self._pull_remote_delta(backend)
                finally:
                    self._release_op()
        with self.lifecycle_lock:
            res = self._stop_locked()
            if should_pull:
                res["pulled"] = pulled
                res["deleted"] = pulled_deleted
                res["pulledChanges"] = pulled + pulled_deleted
            return res

    def dispatch(self, req: dict[str, Any]) -> None:
        req_id = str(req.get("id") or "")
        op = str(req.get("method") or req.get("op") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else req
        try:
            if op == "configure":
                res = self.handle_configure(params)
            elif op == "status":
                res = self.handle_status(params)
            elif op == "reconfigure":
                res = self.handle_reconfigure(params)
            elif op == "tunnel_list":
                res = self.handle_tunnel_list(params)
            elif op == "exec_bash":
                res = self.handle_exec_bash(req_id, params)
            elif op == "cancel":
                res = self.handle_cancel(params)
            elif op == "sync_push":
                res = self.handle_sync_push(params)
            elif op == "review":
                res = self.handle_review(params)
            elif op == "sync_pull":
                res = self.handle_sync_pull(params)
            elif op == "fs_op":
                res = self.handle_fs_op(params)
            elif op == "hibernate":
                res = self.handle_hibernate(params)
            elif op == "stop":
                res = self.handle_stop(params)
            else:
                raise RuntimeError(f"Unknown RPC op: {op}")
            self.emit({"id": req_id, "ok": True, "result": res})
        except Exception as exc:  # noqa: BLE001 — RPC boundary returns structured error response
            self.emit({"id": req_id, "ok": False, "error": str(exc)})

    def shutdown(self) -> None:
        self._shutdown.set()
        self._idle_wakeup.set()
        with self.lifecycle_lock:
            try:
                self._stop_locked()
            except Exception as exc:  # noqa: BLE001 — best-effort shutdown cleanup
                log(f"shutdown cleanup error: {exc}")


def run_doctor(as_json: bool, allow_unauthed: bool) -> int:
    report = run_doctor_checks(cwd=Path.cwd(), require_cloud_provider=False)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_doctor_text(report, "pi-modal-bridge"))
    if report["ok"]:
        return 0
    if allow_unauthed and report["modalSdk"]["ok"]:
        return 0
    return 1


def serve_rpc() -> int:
    bridge = ModalBridge()
    atexit.register(bridge.shutdown)

    def _on_signal(signum: int, _frame: Any) -> None:
        log(f"received signal {signum}, shutting down sandbox")
        bridge.shutdown()
        os._exit(128 + signum)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="pi-modal-rpc")
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                bridge.emit({"id": "", "ok": False, "error": f"Invalid JSON: {exc}"})
                continue
            if not isinstance(req, dict):
                bridge.emit({"id": "", "ok": False, "error": "Request must be a JSON object"})
                continue
            pool.submit(bridge.dispatch, req)
    finally:
        pool.shutdown(wait=False)
        bridge.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pi-modal-bridge",
        description="Persistent Modal sandbox RPC bridge for Pi.",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Check Python, Modal SDK, auth, and cloud provider config.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="With --doctor, output machine-readable JSON.",
    )
    parser.add_argument(
        "--allow-unauthed",
        action="store_true",
        help="With --doctor, exit 0 when Modal SDK is installed even without Modal auth.",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    args = parser.parse_args(argv)

    if args.version:
        print(f"pi-modal-bridge {VERSION}")
        return 0
    if args.doctor:
        return run_doctor(as_json=args.as_json, allow_unauthed=args.allow_unauthed)
    return serve_rpc()


if __name__ == "__main__":
    raise SystemExit(main())
