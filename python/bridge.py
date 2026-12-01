"""Persistent NDJSON RPC bridge between Pi extension and a warm Modal Sandbox."""

from __future__ import annotations

import argparse
import atexit
import base64
import contextlib
import copy
import json
import math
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
from abc import ABC, abstractmethod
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
max_mb = int(payload.get("max_mb") or 100)
max_bytes = max_mb * 1024 * 1024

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
        total_raw = sum(os.lstat(os.path.join(staging, rel)).st_size for rel in changed)
        if total_raw > max_bytes * 4:
            sys.exit("Remote pull uncompressed size exceeds safety cap")
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for rel in changed:
                tar.add(os.path.join(staging, rel), arcname=rel, recursive=False)
    if buf.tell() > max_bytes:
        sys.exit(f"Remote pull archive exceeds maxArchiveMb={max_mb}")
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

REMOTE_COMMIT_PULL_PY = r"""
import json, os, subprocess, sys

payload = json.loads(sys.stdin.read())
ws = payload["workspace_dir"]
git_dir = payload["git_dir"]

env = os.environ.copy()
env["GIT_DIR"] = git_dir
env["GIT_WORK_TREE"] = ws

subprocess.run(["git", "add", "-A"], env=env, check=True)
subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "host-pull"], env=env, check=True)
print("OK")
"""

REMOTE_EXEC_PY = r"""
import json, os, signal, subprocess, sys, time

payload = json.loads(sys.stdin.read())
command = payload["command"]
cwd = payload["cwd"]
pid_file = payload["pid_file"]
timeout_sec = payload.get("timeout_sec")
extra_env = payload.get("env") or {}
timedout_file = f"{pid_file}.timedout" if pid_file else None

os.makedirs(cwd, exist_ok=True)
os.makedirs(os.path.dirname(pid_file), exist_ok=True)
if timedout_file:
    try:
        os.unlink(timedout_file)
    except OSError:
        pass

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
    if timedout_file:
        try:
            with open(timedout_file, "w", encoding="utf-8") as tf:
                tf.write("1")
        except OSError:
            pass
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
import base64, fnmatch, glob, json, os, re, shutil, subprocess, sys

req = json.loads(sys.stdin.read())
op = req["op"]

def respond(data):
    sys.stdout.write(json.dumps({"ok": True, "data": data}))
    sys.exit(0)

def fail(msg):
    sys.stdout.write(json.dumps({"ok": False, "error": msg}))
    sys.exit(0)

def _glob_to_re(pat):
    clean = pat[2:] if pat.startswith("./") else pat
    i, n = 0, len(clean)
    out = ["^"]
    while i < n:
        if clean[i:i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif clean[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif clean[i] == "*":
            out.append("[^/]*")
            i += 1
        elif clean[i] == "?":
            out.append("[^/]")
            i += 1
        elif clean[i] == "[":
            j = clean.find("]", i + 1)
            if j != -1:
                cls = clean[i + 1:j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append("[" + cls + "]")
                i = j + 1
            else:
                out.append(re.escape(clean[i]))
                i += 1
        else:
            out.append(re.escape(clean[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))

try:
    if op == "read":
        p = req["path"]
        raw_max = req.get("maxBytes")
        max_bytes = 10 * 1024 * 1024 if raw_max is None else int(raw_max)
        if max_bytes <= 0:
            fail(f"maxBytes must be positive, got {max_bytes}")
        offset = req.get("offset")
        limit = req.get("limit")

        if offset is None and limit is None:
            st = os.stat(p)
            if st.st_size > max_bytes:
                fail(
                    f"File size ({st.st_size} bytes) exceeds maxBytes limit ({max_bytes} bytes). "
                    "Pass offset/limit to read a slice."
                )
            with open(p, "rb") as f:
                raw = f.read(max_bytes + 1)
            if len(raw) > max_bytes:
                fail(
                    f"File size exceeds maxBytes limit ({max_bytes} bytes). "
                    "Pass offset/limit to read a slice."
                )
            respond({"contentB64": base64.b64encode(raw).decode("ascii")})
        else:
            start_line = max(1, int(offset)) if offset is not None else 1
            max_lines = int(limit) if limit is not None else None
            if max_lines is not None and max_lines < 0:
                fail(f"limit must be non-negative, got {max_lines}")
            chunks = []
            total_bytes = 0
            truncated = False
            with open(p, "rb") as f:
                for line_no, raw_line in enumerate(f, start=1):
                    if line_no < start_line:
                        continue
                    if max_lines is not None and len(chunks) >= max_lines:
                        truncated = True
                        break
                    if total_bytes + len(raw_line) > max_bytes:
                        remaining = max_bytes - total_bytes
                        if remaining > 0 and not chunks:
                            chunks.append(raw_line[:remaining])
                            total_bytes += remaining
                        truncated = True
                        break
                    chunks.append(raw_line)
                    total_bytes += len(raw_line)
            data = b"".join(chunks)
            respond({
                "contentB64": base64.b64encode(data).decode("ascii"),
                "truncated": truncated,
                "linesRead": len(chunks),
                "startLine": start_line,
            })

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

    elif op == "stat":
        p = req["path"]
        exists = os.path.exists(p)
        is_dir = os.path.isdir(p) if exists else False
        respond({"exists": exists, "isDirectory": is_dir})

    elif op == "ls":
        p = req["path"]
        if not os.path.exists(p):
            respond({"exists": False, "isDirectory": False, "entries": [], "entryTypes": {}})
        is_dir = os.path.isdir(p)
        entries = []
        entry_types = {}
        if is_dir:
            with os.scandir(p) as it:
                for entry in it:
                    name = entry.name
                    entries.append(name)
                    try:
                        if entry.is_symlink():
                            entry_types[name] = "symlink"
                        elif entry.is_dir(follow_symlinks=False):
                            entry_types[name] = "dir"
                        elif entry.is_file(follow_symlinks=False):
                            entry_types[name] = "file"
                        else:
                            entry_types[name] = "other"
                    except OSError:
                        entry_types[name] = "other"
        respond({
            "exists": True,
            "isDirectory": is_dir,
            "entries": entries,
            "entryTypes": entry_types,
        })

    elif op == "find":
        search_path = req["searchPath"]
        pattern = str(req.get("pattern") or "*")
        limit = max(1, int(req.get("limit") or 1000))
        ignore = [str(ig) for ig in (req.get("ignore") or []) if ig]
        if "\x00" in pattern or any("\x00" in ig for ig in ignore):
            fail("Invalid NUL byte in find pattern or ignore list")
        if not os.path.exists(search_path):
            respond({"exists": False, "results": []})

        norm_search = os.path.normpath(search_path)
        results = []
        fd_bin = shutil.which("fdfind") or shutil.which("fd")
        if fd_bin:
            cmd = [fd_bin, "--glob", "--color=never", "--hidden", "--max-results", str(limit)]
            cmd.extend(["--exclude=.git", "--exclude=node_modules"])
            for ig in ignore:
                cmd.append(f"--exclude={ig}")
            if "/" in pattern:
                cmd.append("--full-path")
                clean_pat = pattern[2:] if pattern.startswith("./") else pattern
                if clean_pat.startswith("/"):
                    fd_pat = clean_pat
                else:
                    prefix = "" if norm_search == "/" else glob.escape(norm_search.rstrip("/"))
                    fd_pat = f"{prefix}/{clean_pat}"
                cmd.extend(["--", fd_pat, norm_search])
            else:
                cmd.extend(["--", pattern, norm_search])
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                rel = os.path.relpath(line, norm_search).replace(os.sep, "/")
                if rel != ".":
                    results.append(rel)
        else:
            rg_bin = shutil.which("rg")
            if rg_bin:
                clean_pat = pattern[2:] if pattern.startswith("./") else pattern
                cmd = [
                    rg_bin,
                    "--files",
                    "--hidden",
                    f"--glob={clean_pat}",
                    "--glob=!.git",
                    "--glob=!node_modules",
                ]
                for ig in ignore:
                    ig_val = ig[1:] if ig.startswith("!") else ig
                    cmd.append(f"--glob=!{ig_val}")
                is_dir_search = os.path.isdir(norm_search)
                if is_dir_search:
                    cmd.extend(["--", "."])
                    proc = subprocess.run(
                        cmd,
                        cwd=norm_search,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=False,
                    )
                else:
                    cmd.extend(["--", norm_search])
                    proc = subprocess.run(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=False,
                    )
                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    rel = (
                        os.path.normpath(line).replace(os.sep, "/")
                        if is_dir_search
                        else os.path.basename(line)
                    )
                    if rel != ".":
                        results.append(rel)
                        if len(results) >= limit:
                            break
            else:
                pat_has_slash = "/" in pattern
                pat_re = _glob_to_re(pattern)
                ignore_rules = []
                for ig in ignore:
                    ig_clean = ig.rstrip("/")
                    if ig_clean:
                        ignore_rules.append((ig_clean, "/" in ig_clean, _glob_to_re(ig_clean)))

                def _is_ignored(rel_posix, name):
                    parts = rel_posix.split("/")
                    for ig_clean, has_slash, ig_re in ignore_rules:
                        if has_slash:
                            if ig_re.match(rel_posix):
                                return True
                        else:
                            if ig_re.match(name) or any(ig_re.match(part) for part in parts):
                                return True
                    return False

                for root, dirs, files in os.walk(norm_search):
                    kept_dirs = []
                    for d in dirs:
                        if d in {".git", "node_modules"}:
                            continue
                        d_rel = os.path.relpath(os.path.join(root, d), norm_search).replace(os.sep, "/")
                        if _is_ignored(d_rel, d):
                            continue
                        kept_dirs.append(d)
                    dirs[:] = kept_dirs
                    for name in files:
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, norm_search).replace(os.sep, "/")
                        if _is_ignored(rel, name):
                            continue
                        matched = pat_re.match(rel) if pat_has_slash else pat_re.match(name)
                        if matched:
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
                "--glob=!.git",
            ]
            if ignore_case:
                cmd.append("--ignore-case")
            if literal:
                cmd.append("--fixed-strings")
            if glob_pat:
                cmd.append(f"--glob={glob_pat}")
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


def _parse_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid numeric value: {value!r}") from exc


def _parse_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid integer value: {value!r}") from exc


# ---------- Backends ----------


class BaseBackend(ABC):
    workspace_dir: str
    tmp_dir: str
    sandbox_id: str | None

    @abstractmethod
    def start(self, snapshot_image_id: str | None = None) -> str:
        """Start the backend and return its sandbox ID."""

    def get_tunnels(self, ports: list[int]) -> dict[str, str]:
        return {}

    def resolve_path(self, guest_path: str) -> str:
        return guest_path

    @abstractmethod
    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Run a command and collect its output."""

    @abstractmethod
    def exec_bash_stream(
        self,
        req_id: str,
        command: str,
        guest_cwd: str,
        timeout_sec: float | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> tuple[int, bool]:
        """Stream command output and report timeout status."""

    def cancel_exec(self, target_id: str, wait_for_pid: bool = False) -> str:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", target_id)
        pid_file = f"{self.tmp_dir}/pi-exec-{safe_id}.pid"
        rc, out, _err = self.run_exec(
            ["python3", "-c", REMOTE_CANCEL_PY, pid_file, "1" if wait_for_pid else "0"],
            timeout=10,
        )
        return out.decode("utf-8", errors="replace").strip() or f"rc={rc}"

    @abstractmethod
    def snapshot_and_terminate(self) -> str:
        """Save a restorable snapshot and stop the backend."""

    @abstractmethod
    def terminate(self) -> None:
        """Release the sandbox resources."""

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
        cpu = _parse_float(self.config.get("cpu") or 4)
        memory = _parse_int(self.config.get("memoryMb") or 8192)
        timeout = _parse_int(self.config.get("sandboxTimeoutSec") or 3600)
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
        return rc, out, err

    def exec_bash_stream(
        self,
        req_id: str,
        command: str,
        guest_cwd: str,
        timeout_sec: float | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> tuple[int, bool]:
        if self.sb is None:
            raise RuntimeError("Modal sandbox is not running")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", req_id)
        pid_file = f"{self.tmp_dir}/pi-exec-{safe_id}.pid"
        timedout_file = f"{pid_file}.timedout"
        payload = json.dumps(
            {
                "command": command,
                "cwd": guest_cwd,
                "pid_file": pid_file,
                "timeout_sec": timeout_sec,
                "env": extra_env,
            }
        ).encode("utf-8")

        exec_timeout = (math.ceil(timeout_sec) + 30) if timeout_sec and timeout_sec > 0 else None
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
        timed_out = False
        if rc == 124 and timeout_sec and timeout_sec > 0:
            try:
                check_rc, check_out, _ = self.run_exec(
                    [
                        "python3",
                        "-c",
                        (
                            "import os, sys; p = sys.stdin.read().strip()\n"
                            "if p and os.path.isfile(p):\n"
                            "    try: os.unlink(p)\n"
                            "    except OSError: pass\n"
                            "    sys.stdout.write('1')\n"
                            "else:\n"
                            "    sys.stdout.write('0')\n"
                        ),
                    ],
                    stdin_bytes=timedout_file.encode("utf-8"),
                    timeout=10,
                )
                timed_out = check_rc == 0 and check_out.strip() == b"1"
            except Exception:  # noqa: BLE001 — fallback conservatively if marker check fails
                timed_out = False
        return rc, timed_out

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
                tar.extractall(path=self._root, filter="data")
        for directory in (self.workspace_dir, self.tmp_dir, self.home_dir):
            Path(directory).mkdir(parents=True, exist_ok=True)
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
        timeout_sec: float | None,
        extra_env: dict[str, str],
        on_chunk: Callable[[str, bytes], None],
    ) -> tuple[int, bool]:
        if self._root is None:
            raise RuntimeError("LocalExecBackend is not running")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", req_id)
        pid_file = f"{self.tmp_dir}/pi-exec-{safe_id}.pid"
        timedout_file = f"{pid_file}.timedout"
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
                "pid_file": pid_file,
                "timeout_sec": timeout_sec,
                "env": mapped_env,
            }
        ).encode("utf-8")

        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", REMOTE_EXEC_PY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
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
        timed_out = False
        if timedout_file and os.path.isfile(timedout_file):
            timed_out = True
            with contextlib.suppress(OSError):
                Path(timedout_file).unlink(missing_ok=True)
        return rc, timed_out

    def snapshot_and_terminate(self) -> str:
        if self._root is None:
            raise RuntimeError("LocalExecBackend is not running")
        fd, snap_file = tempfile.mkstemp(prefix="pi-modal-bridge-snap-", suffix=".tar.gz")
        os.close(fd)
        with tarfile.open(snap_file, mode="w:gz") as tar:
            for item in self._root.iterdir():
                tar.add(item, arcname=item.name)
        self.terminate()
        return f"snap:{snap_file}"

    def terminate(self) -> None:
        root = self._root
        self._root = None
        self.sandbox_id = None
        if root is not None:
            try:
                shutil.rmtree(root)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log(f"warning: could not remove {root}: {exc}")

    def cleanup_snapshot(self, snapshot_image_id: str | None) -> None:
        _cleanup_local_snapshot(snapshot_image_id)


def _cleanup_local_snapshot(snapshot_image_id: str | None) -> None:
    if snapshot_image_id and snapshot_image_id.startswith("snap:"):
        snap_path = Path(snapshot_image_id[5:])
        with contextlib.suppress(OSError):
            if snap_path.is_file():
                snap_path.unlink()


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

CPU_MIN = 0.125
CPU_MAX = 64.0
MEMORY_MB_MIN = 128
MEMORY_MB_MAX = 335872
SANDBOX_TIMEOUT_MIN = 60
SANDBOX_TIMEOUT_MAX = 86400
IDLE_TIMEOUT_MIN = 0.0
IDLE_TIMEOUT_MAX = 86400.0
MAX_ARCHIVE_MB_MIN = 1
MAX_ARCHIVE_MB_MAX = 2048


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
        self._live_config: dict[str, Any] | None = None
        self.cwd = Path.cwd()
        self.mode = "off"

        self.lifecycle_lock = threading.RLock()
        self._state_cv = threading.Condition(self.lifecycle_lock)
        self._transitioning: str | None = None
        self.sync_lock = threading.Lock()
        self.bash_sync_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.exec_lock = threading.Lock()

        self.state = "cold"
        self.activity: str | None = None
        self.tunnels: dict[str, str] = {}
        self.backend: BaseBackend | None = None
        self._inflight_backend: BaseBackend | None = None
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
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._shutdown.set()
                self._idle_wakeup.set()

    def _effective_spec_source_locked(self) -> dict[str, Any]:
        if self.state == "running" and self._live_config is not None:
            return self._live_config
        return self.config

    def _emit_state(self) -> None:
        spec_src = self._effective_spec_source_locked()
        self.emit(
            {
                "type": "event",
                "event": "state",
                "state": self.state,
                "activity": self.activity,
                "cpu": _parse_float(spec_src.get("cpu") or 4),
                "memoryMb": _parse_int(spec_src.get("memoryMb") or 8192),
                "gpu": spec_src.get("gpu") or None,
                "ports": list(spec_src.get("ports") or []),
                "volumes": dict(spec_src.get("volumes") or {}),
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

    def _wait_for_settled_locked(self) -> None:
        while self._transitioning is not None:
            self._state_cv.wait()

    def _ensure_mock_volumes_root(self) -> Path:
        if self._mock_volumes_root is None or not self._mock_volumes_root.exists():
            self._mock_volumes_root = Path(tempfile.mkdtemp(prefix="pi-modal-mock-vols-"))
        return self._mock_volumes_root

    def _cleanup_mock_volumes(self) -> None:
        root = self._mock_volumes_root
        self._mock_volumes_root = None
        if root is not None:
            try:
                shutil.rmtree(root)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log(f"warning: could not remove {root}: {exc}")

    def _make_backend(self) -> BaseBackend:
        cfg = copy.deepcopy(self.config)
        if self.backend_kind == "local-exec":
            return LocalExecBackend(cfg, self._ensure_mock_volumes_root())
        return ModalContainerBackend(self.pi_version, cfg)

    def _status_dict_locked(self) -> dict[str, Any]:
        allow_home = bool(self.config.get("allowHomeDirSync", False))
        spec_src = self._effective_spec_source_locked()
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
            "cpu": _parse_float(spec_src.get("cpu") or 4),
            "memoryMb": _parse_int(spec_src.get("memoryMb") or 8192),
            "gpu": spec_src.get("gpu") or None,
            "activeOps": self.active_ops,
            "idleTimeoutSec": self.config.get("idleTimeoutSec"),
            "ports": list(spec_src.get("ports") or []),
            "volumes": dict(spec_src.get("volumes") or {}),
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
                cpu_val = _parse_float(val)
                if not math.isfinite(cpu_val) or cpu_val < CPU_MIN or cpu_val > CPU_MAX:
                    raise ValueError(f"cpu must be between {CPU_MIN} and {CPU_MAX}, got {cpu_val}")
                validated["cpu"] = cpu_val
            elif key == "memoryMb":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid memoryMb value: {val!r}")
                num = _parse_float(val)
                if not math.isfinite(num) or not num.is_integer():
                    raise ValueError(f"Invalid memoryMb value: {val!r}")
                mem_val = _parse_int(num)
                if mem_val < MEMORY_MB_MIN or mem_val > MEMORY_MB_MAX:
                    raise ValueError(
                        f"memoryMb must be between {MEMORY_MB_MIN} and {MEMORY_MB_MAX}, "
                        f"got {mem_val}"
                    )
                validated["memoryMb"] = mem_val
            elif key == "gpu":
                validated["gpu"] = _normalize_gpu(val)
            elif key == "sandboxTimeoutSec":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid sandboxTimeoutSec value: {val!r}")
                num = _parse_float(val)
                if not math.isfinite(num) or not num.is_integer():
                    raise ValueError(f"Invalid sandboxTimeoutSec value: {val!r}")
                st_val = _parse_int(num)
                if st_val < SANDBOX_TIMEOUT_MIN or st_val > SANDBOX_TIMEOUT_MAX:
                    raise ValueError(
                        f"sandboxTimeoutSec must be between {SANDBOX_TIMEOUT_MIN} and "
                        f"{SANDBOX_TIMEOUT_MAX}, got {st_val}"
                    )
                validated["sandboxTimeoutSec"] = st_val
            elif key == "idleTimeoutSec":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid idleTimeoutSec value: {val!r}")
                idle_val = _parse_float(val)
                if (
                    not math.isfinite(idle_val)
                    or idle_val < IDLE_TIMEOUT_MIN
                    or idle_val > IDLE_TIMEOUT_MAX
                ):
                    raise ValueError(
                        f"idleTimeoutSec must be between {IDLE_TIMEOUT_MIN} and "
                        f"{IDLE_TIMEOUT_MAX}, got {idle_val}"
                    )
                validated["idleTimeoutSec"] = idle_val
            elif key == "maxArchiveMb":
                if val is None or isinstance(val, bool):
                    raise ValueError(f"Invalid maxArchiveMb value: {val!r}")
                num = _parse_float(val)
                if not math.isfinite(num) or not num.is_integer():
                    raise ValueError(f"Invalid maxArchiveMb value: {val!r}")
                max_val = _parse_int(num)
                if max_val < MAX_ARCHIVE_MB_MIN or max_val > MAX_ARCHIVE_MB_MAX:
                    raise ValueError(
                        f"maxArchiveMb must be between {MAX_ARCHIVE_MB_MIN} and "
                        f"{MAX_ARCHIVE_MB_MAX}, got {max_val}"
                    )
                validated["maxArchiveMb"] = max_val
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
            raw_idle = self.config.get("idleTimeoutSec")
            idle_sec = 600.0 if raw_idle is None else _parse_float(raw_idle)
            poll_interval = (
                10.0
                if idle_sec <= 0
                else (
                    0.25
                    if idle_sec <= 5
                    else (0.5 if idle_sec <= 10 else (2.0 if idle_sec <= 30 else 10.0))
                )
            )
            self._idle_wakeup.wait(poll_interval)
            self._idle_wakeup.clear()
            if self._shutdown.is_set():
                break
            raw_idle = self.config.get("idleTimeoutSec")
            idle_sec = 600.0 if raw_idle is None else _parse_float(raw_idle)
            if idle_sec <= 0:
                continue
            should_hibernate = False
            with self._state_cv:
                if (
                    self._transitioning is None
                    and self.state == "running"
                    and self.active_ops == 0
                    and (time.monotonic() - self.last_used) >= idle_sec
                ):
                    should_hibernate = True
            if should_hibernate:
                try:
                    log(f"idle timeout ({idle_sec}s) reached; hibernating sandbox")
                    self._hibernate(require_idle=True)
                except Exception as exc:  # noqa: BLE001 — idle thread must stay alive
                    log(f"idle hibernate failed: {exc}")

    def _hibernate(self, *, require_idle: bool = False) -> dict[str, Any]:
        with self._state_cv:
            if require_idle:
                if (
                    self._transitioning is not None
                    or self.state != "running"
                    or self.backend is None
                    or self.active_ops > 0
                ):
                    return self._status_dict_locked()
            else:
                self._wait_for_settled_locked()
                if self.active_ops > 0:
                    raise RuntimeError("Cannot hibernate while commands are running")
                if self.state != "running" or self.backend is None:
                    return self._status_dict_locked()

            backend = self.backend
            old_snap = self.snapshot_image_id
            self._transitioning = "hibernating"
            self.state = "hibernating"
            self.activity = "hibernating"
            self._emit_state()

        try:
            snap_id = backend.snapshot_and_terminate()
        except Exception:
            with self._state_cv:
                if backend.sandbox_id:
                    self.state = "running"
                else:
                    self.state = "cold"
                    self.backend = None
                    self._live_config = None
                    self.tunnels = {}
                self.activity = None
                self._transitioning = None
                self._emit_state()
                self._state_cv.notify_all()
            raise

        if old_snap and old_snap != snap_id:
            with contextlib.suppress(Exception):
                backend.cleanup_snapshot(old_snap)

        with self._state_cv:
            self.snapshot_image_id = snap_id
            self.backend = None
            self._live_config = None
            self.tunnels = {}
            self.state = "hibernated"
            self.activity = None
            self._transitioning = None
            self._emit_state()
            self._state_cv.notify_all()
            return self._status_dict_locked()

    def _cancel_active_execs(self, backend: BaseBackend | None) -> None:
        if backend is None:
            return
        with self.exec_lock:
            active_ids = list(self._running_execs)
            self._cancelled_ids.update(active_ids)
        for target_id in active_ids:
            with contextlib.suppress(Exception):
                backend.cancel_exec(target_id, wait_for_pid=True)

    def _stop_sandbox(
        self,
        *,
        should_pull: bool = False,
        allow_force: bool = True,
    ) -> dict[str, Any]:
        pulled = 0
        pulled_deleted = 0
        with self._state_cv:
            self._wait_for_settled_locked()
            if self.active_ops > 0 and not allow_force:
                raise RuntimeError(
                    "Cannot stop sandbox while commands are running; pass force=true or cancel first."
                )
            prev_state = self.state
            can_pull = should_pull and prev_state in {"running", "hibernated"}
            if can_pull:
                allow_home = bool(self.config.get("allowHomeDirSync", False))
                if is_unsafe_sync_root(self.cwd, allow_home):
                    raise RuntimeError(
                        f"Refusing to pull into home/root directory ({self.cwd.resolve()}). "
                        "Open pi inside a project directory before pulling."
                    )

            backend = self.backend
            old_snap = self.snapshot_image_id
            pull_backend: BaseBackend | None = None
            if can_pull and prev_state == "hibernated" and old_snap is not None:
                pull_backend = self._make_backend()
                self._inflight_backend = pull_backend

            had_active = self.active_ops > 0
            self._transitioning = "stopping"
            self.activity = "stopping sandbox"
            self._emit_state()

        if had_active:
            self._cancel_active_execs(backend)
            deadline = time.monotonic() + 2.0
            with self._state_cv:
                while self.active_ops > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._state_cv.wait(timeout=remaining)

        if can_pull:
            try:
                if pull_backend is not None:
                    pull_backend.start(snapshot_image_id=old_snap)
                    pulled, pulled_deleted = self._pull_remote_delta(pull_backend)
                elif backend is not None:
                    pulled, pulled_deleted = self._pull_remote_delta(backend)
            except Exception:
                if pull_backend is not None:
                    with contextlib.suppress(Exception):
                        pull_backend.terminate()
                with self._state_cv:
                    self._inflight_backend = None
                    self.activity = None
                    self._transitioning = None
                    self._emit_state()
                    self._state_cv.notify_all()
                raise
            finally:
                if pull_backend is not None:
                    with contextlib.suppress(Exception):
                        pull_backend.terminate()

        if backend is not None:
            with contextlib.suppress(Exception):
                backend.terminate()
            with contextlib.suppress(Exception):
                backend.cleanup_snapshot(old_snap)
        else:
            _cleanup_local_snapshot(old_snap)
        self._cleanup_mock_volumes()

        with self._state_cv:
            self.backend = None
            self._inflight_backend = None
            self._live_config = None
            self.snapshot_image_id = None
            self.seeded = False
            self.seeded_empty_home = False
            self.host_manifest = {}
            self.tunnels = {}
            self.activity = None
            self.state = "cold"
            self._transitioning = None
            self._emit_state()
            self._state_cv.notify_all()
            res = self._status_dict_locked()
            if should_pull:
                res["pulled"] = pulled
                res["deleted"] = pulled_deleted
                res["pulledChanges"] = pulled + pulled_deleted
            return res

    def _ensure_running_and_acquire(
        self, require_safe_sync: bool
    ) -> tuple[BaseBackend, str | None]:
        warning: str | None = None
        with self._state_cv:
            while True:
                if self._shutdown.is_set():
                    raise RuntimeError("Bridge is shutting down")
                if self._transitioning is not None:
                    self._state_cv.wait()
                    continue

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

                self._transitioning = "starting"
                self.state = "starting"
                self.activity = "booting sandbox"
                boot_config = copy.deepcopy(self.config)
                snap_id = self.snapshot_image_id
                resuming = snap_id is not None
                needs_seed = not resuming and not self.seeded
                ports = list(boot_config.get("ports") or [])
                new_backend = self._make_backend()
                self._inflight_backend = new_backend
                self._emit_state()
                break

        try:
            new_backend.start(snapshot_image_id=snap_id)
            if self._shutdown.is_set():
                raise RuntimeError("Bridge is shutting down")
            if needs_seed:
                self._set_activity("pushing delta")
                warning = self._seed_workspace(new_backend, unsafe_root)
            tunnels = new_backend.get_tunnels(ports)
        except BaseException:
            with contextlib.suppress(Exception):
                new_backend.terminate()
            with self._state_cv:
                self._inflight_backend = None
                self.tunnels = {}
                self.activity = None
                self.state = "hibernated" if self.snapshot_image_id else "cold"
                self._transitioning = None
                self._emit_state()
                self._state_cv.notify_all()
            raise

        shutdown_abort = False
        with self._state_cv:
            self._inflight_backend = None
            if self._shutdown.is_set():
                shutdown_abort = True
                self.tunnels = {}
                self.activity = None
                self.state = "hibernated" if self.snapshot_image_id else "cold"
                self._transitioning = None
                self._state_cv.notify_all()
            else:
                self.backend = new_backend
                self._live_config = copy.deepcopy(boot_config)
                if needs_seed:
                    self.seeded = True
                self.tunnels = tunnels
                self.state = "running"
                self.activity = None
                self.active_ops += 1
                self.last_used = time.monotonic()
                self._transitioning = None
                self._emit_state()
                self._state_cv.notify_all()
        if shutdown_abort:
            with contextlib.suppress(Exception):
                new_backend.terminate()
            raise RuntimeError("Bridge is shutting down")
        return new_backend, warning

    def _release_op(self) -> None:
        with self._state_cv:
            self.active_ops = max(0, self.active_ops - 1)
            self.last_used = time.monotonic()
            if self.active_ops == 0:
                if self.activity is not None and self._transitioning is None:
                    self.activity = None
                    self._emit_state()
                self._state_cv.notify_all()

    def _seed_workspace(self, backend: BaseBackend, unsafe_root: bool) -> str | None:
        sync_dotenv = bool(self.config.get("syncDotEnv", False))
        max_mb = _parse_int(self.config.get("maxArchiveMb") or DEFAULT_MAX_ARCHIVE_MB)
        warning: str | None = None

        with self.sync_lock:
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

            extra_excludes = sorted(d for d in EXCLUDED_WALK_DIRS if d != ".git")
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
        max_mb = _parse_int(self.config.get("maxArchiveMb") or DEFAULT_MAX_ARCHIVE_MB)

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
        max_mb = _parse_int(self.config.get("maxArchiveMb") or DEFAULT_MAX_ARCHIVE_MB)

        with self.sync_lock:
            self._set_activity("pulling delta")
            git_dir = f"{backend.tmp_dir}/pi-sync-git"
            payload = json.dumps(
                {
                    "workspace_dir": backend.workspace_dir,
                    "git_dir": git_dir,
                    "max_mb": max_mb,
                }
            ).encode("utf-8")
            rc, out, err = backend.run_exec(
                ["python3", "-c", REMOTE_PULL_DELTA_PY], stdin_bytes=payload, timeout=180
            )
            if rc != 0:
                raise RuntimeError(
                    f"Failed to pull remote delta: {err.decode('utf-8', errors='replace').strip()}"
                )
            try:
                data = json.loads(out)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Invalid remote pull response; delta not acknowledged") from exc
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

        new_cwd_raw = params.get("cwd")
        new_cwd = Path(str(new_cwd_raw)).expanduser().resolve() if new_cwd_raw else None

        stop_old = False
        old_backend: BaseBackend | None = None
        old_snap: str | None = None

        with self._state_cv:
            self._wait_for_settled_locked()
            if new_cwd is not None and new_cwd != self.cwd.resolve():
                if self.active_ops > 0:
                    raise RuntimeError(
                        "Cannot change workspace directory while commands are running"
                    )
                if (
                    self.state != "cold"
                    or self.backend is not None
                    or self.snapshot_image_id is not None
                ):
                    stop_old = True
                    old_backend = self.backend
                    old_snap = self.snapshot_image_id
                    self._transitioning = "stopping"
                    self.activity = "stopping sandbox"
                    self._emit_state()
                else:
                    self.cwd = new_cwd

            if not stop_old:
                if params.get("mode"):
                    self.mode = str(params["mode"])
                prev_src = self._effective_spec_source_locked()
                prev_specs = (
                    prev_src.get("cpu"),
                    prev_src.get("memoryMb"),
                    prev_src.get("gpu"),
                    tuple(prev_src.get("ports") or ()),
                    dict(prev_src.get("volumes") or {}),
                )
                self.config.update(validated)
                next_src = self._effective_spec_source_locked()
                next_specs = (
                    next_src.get("cpu"),
                    next_src.get("memoryMb"),
                    next_src.get("gpu"),
                    tuple(next_src.get("ports") or ()),
                    dict(next_src.get("volumes") or {}),
                )
                if next_specs != prev_specs:
                    self._emit_state()
                self._idle_wakeup.set()
                return self._status_dict_locked()

        if old_backend is not None:
            with contextlib.suppress(Exception):
                old_backend.terminate()
            with contextlib.suppress(Exception):
                old_backend.cleanup_snapshot(old_snap)
        else:
            _cleanup_local_snapshot(old_snap)
        self._cleanup_mock_volumes()

        with self._state_cv:
            self.backend = None
            self._live_config = None
            self.snapshot_image_id = None
            self.seeded = False
            self.seeded_empty_home = False
            self.host_manifest = {}
            self.tunnels = {}
            self.activity = None
            self.state = "cold"
            if new_cwd is not None:
                self.cwd = new_cwd
            if params.get("mode"):
                self.mode = str(params["mode"])
            self.config.update(validated)
            self._transitioning = None
            self._emit_state()
            self._state_cv.notify_all()
            self._idle_wakeup.set()
            return self._status_dict_locked()

    def handle_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        with self.lifecycle_lock:
            return self._status_dict_locked()

    def handle_reconfigure(self, params: dict[str, Any]) -> dict[str, Any]:
        validated = self._validate_config_patch(params)

        with self._state_cv:
            self._wait_for_settled_locked()
            prev_config = copy.deepcopy(self.config)
            live_ref = (
                self._live_config
                if (self.state == "running" and self._live_config is not None)
                else self.config
            )
            if (
                self.state == "running"
                and "image" in validated
                and validated["image"] != live_ref.get("image")
            ):
                raise RuntimeError(
                    "Image changes cannot be hot-swapped on a running sandbox; "
                    "run /modal stop first."
                )
            if self.state == "running" and self.active_ops > 0:
                raise RuntimeError("Cannot reconfigure while commands are running")

            candidate = {**self.config, **validated}
            container_changed = any(
                candidate.get(key) != live_ref.get(key) for key in _CONTAINER_SPEC_KEYS
            )
            self.config.update(validated)
            self._idle_wakeup.set()

            if self.state != "running" or self.backend is None:
                self._emit_state()
                return {**self._status_dict_locked(), "hotSwapped": False}

            if not container_changed:
                return {**self._status_dict_locked(), "hotSwapped": False}

            old_backend = self.backend
            old_snap = self.snapshot_image_id
            new_config = copy.deepcopy(self.config)
            ports = list(new_config.get("ports") or [])
            self._transitioning = "reconfiguring"
            self.activity = "hot-swapping sandbox"
            self._emit_state()

        try:
            snap_id = old_backend.snapshot_and_terminate()
        except Exception:
            with self._state_cv:
                self.config = prev_config
                if old_backend.sandbox_id:
                    self.state = "running"
                else:
                    self.state = "cold"
                    self.backend = None
                    self._live_config = None
                    self.tunnels = {}
                self.activity = None
                self._transitioning = None
                self._emit_state()
                self._state_cv.notify_all()
            raise

        if old_snap and old_snap != snap_id:
            with contextlib.suppress(Exception):
                old_backend.cleanup_snapshot(old_snap)

        with self._state_cv:
            self.snapshot_image_id = snap_id
            self.backend = None
            self._live_config = None
            self.tunnels = {}
            new_backend = self._make_backend()
            self._inflight_backend = new_backend

        try:
            new_backend.start(snapshot_image_id=snap_id)
            tunnels = new_backend.get_tunnels(ports)
        except Exception:
            with contextlib.suppress(Exception):
                new_backend.terminate()
            with self._state_cv:
                self._inflight_backend = None
                self.config = prev_config
                self.backend = None
                self._live_config = None
                self.tunnels = {}
                self.activity = None
                self.state = "hibernated"
                self._transitioning = None
                self._emit_state()
                self._state_cv.notify_all()
            raise

        with self._state_cv:
            self._inflight_backend = None
            self.backend = new_backend
            self._live_config = copy.deepcopy(new_config)
            self.tunnels = tunnels
            self.state = "running"
            self.activity = None
            self.last_used = time.monotonic()
            self._transitioning = None
            self._emit_state()
            self._state_cv.notify_all()
            return {**self._status_dict_locked(), "hotSwapped": True}

    def handle_tunnel_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        with self.lifecycle_lock:
            spec_src = self._effective_spec_source_locked()
            ports = list(spec_src.get("ports") or [])
            backend = self.backend if self.state == "running" else None
            if backend is None:
                self.tunnels = {}
                return {"ports": ports, "tunnels": {}}

        refreshed = backend.get_tunnels(ports)
        with self.lifecycle_lock:
            if self.state == "running" and self.backend is backend:
                if refreshed != self.tunnels:
                    self.tunnels = refreshed
                    self._emit_state()
                return {"ports": ports, "tunnels": dict(self.tunnels)}
            return {"ports": ports, "tunnels": dict(self.tunnels)}

    def handle_exec_bash(self, req_id: str, params: dict[str, Any]) -> dict[str, Any]:
        command = str(params.get("command") or "")
        guest_cwd = str(params.get("cwd") or params.get("guestCwd") or "/workspace")
        timeout_sec = params.get("timeoutSec")
        if timeout_sec is not None:
            timeout_sec = _parse_float(timeout_sec)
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

        lock_ctx = self.bash_sync_lock if (sync_push or sync_pull) else contextlib.nullcontext()
        with lock_ctx:
            backend, warning = self._ensure_running_and_acquire(
                require_safe_sync=sync_push or sync_pull
            )
            pushed = 0
            pushed_deleted = 0
            pulled = 0
            pulled_deleted = 0
            cancelled = False
            timed_out = False
            exit_code = 1
            push_succeeded = not sync_push
            exec_exc: BaseException | None = None
            try:
                if sync_push:
                    pushed, pushed_deleted = self._push_host_delta(backend)
                    push_succeeded = True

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
                            "dataB64": base64.b64encode(chunk).decode("ascii"),
                        }
                    )

                try:
                    exit_code, timed_out = backend.exec_bash_stream(
                        req_id=req_id,
                        command=command,
                        guest_cwd=guest_cwd,
                        timeout_sec=timeout_sec,
                        extra_env=extra_env,
                        on_chunk=on_chunk,
                    )
                except BaseException as exc:
                    exec_exc = exc
                    raise
                finally:
                    with self.exec_lock:
                        self._running_execs.discard(req_id)
                        cancelled = req_id in self._cancelled_ids
                        self._cancelled_ids.discard(req_id)
            finally:
                try:
                    if sync_pull and push_succeeded:
                        try:
                            pulled, pulled_deleted = self._pull_remote_delta(backend)
                        except Exception as pull_exc:
                            if exec_exc is not None:
                                log(
                                    f"warning: remote sync-back failed after command error: {pull_exc}"
                                )
                            else:
                                raise
                finally:
                    self._release_op()

        warnings_list = [warning] if warning else []
        return {
            "exitCode": exit_code,
            "cancelled": cancelled,
            "timedOut": timed_out,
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
        return self._hibernate(require_idle=False)

    def handle_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        should_pull = bool(params.get("pull", False))
        force = params.get("force")
        allow_force = True if force is None else bool(force)
        return self._stop_sandbox(should_pull=should_pull, allow_force=allow_force)

    def dispatch(self, req: dict[str, Any]) -> None:
        req_id = str(req.get("id") or "")
        op = str(req.get("method") or req.get("op") or "")
        nested = req.get("params")
        params = nested if isinstance(nested, dict) else req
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

    def shutdown(self, *, nonblocking: bool = False) -> None:
        self._shutdown.set()
        self._idle_wakeup.set()
        acquired = (
            self.lifecycle_lock.acquire(blocking=False)
            if nonblocking
            else self.lifecycle_lock.acquire(timeout=1.0)
        )
        backend: BaseBackend | None = None
        inflight: BaseBackend | None = None
        old_snap: str | None = None
        if acquired:
            try:
                backend = self.backend
                inflight = self._inflight_backend
                old_snap = self.snapshot_image_id
                self.backend = None
                self._inflight_backend = None
                self._live_config = None
                self.snapshot_image_id = None
                self.seeded = False
                self.seeded_empty_home = False
                self.host_manifest = {}
                self.tunnels = {}
                self.activity = None
                self.state = "cold"
                self._transitioning = None
                self._state_cv.notify_all()
            finally:
                self.lifecycle_lock.release()
        else:
            backend = self.backend
            inflight = self._inflight_backend
            old_snap = self.snapshot_image_id

        for target in (backend, inflight):
            if target is not None:
                try:
                    target.terminate()
                except Exception as exc:  # noqa: BLE001 — best-effort shutdown cleanup
                    log(f"shutdown terminate error: {exc}")
        if old_snap is not None:
            try:
                if backend is not None:
                    backend.cleanup_snapshot(old_snap)
                else:
                    _cleanup_local_snapshot(old_snap)
            except Exception as exc:  # noqa: BLE001 — best-effort shutdown cleanup
                log(f"shutdown snapshot cleanup error: {exc}")
        self._cleanup_mock_volumes()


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
        bridge.shutdown(nonblocking=True)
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
