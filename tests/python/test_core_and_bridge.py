"""Comprehensive offline pytest suite for pi-modal Python core, bridge, and worker."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import queue
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pi_modal_core import (
    ImageSpec,
    apply_sync_back,
    build_modal_image,
    build_workspace_tar_gz,
    is_local_or_loopback_url,
    is_secret_relpath,
    is_unsafe_sync_root,
    load_project_modal_config,
    load_project_modal_config_with_warnings,
    normalize_ports,
    normalize_volume_map,
    resolve_pi_agent_dir,
    resolve_pi_cloud_config,
    resolve_volumes,
    validate_mount_path,
    validate_safe_relpath,
)
from worker import resolve_worker_runtime_config

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_BIN = REPO_ROOT / "bin" / "pi-modal-bridge"
WORKER_BIN = REPO_ROOT / "bin" / "pi-modal-worker"


# ---------- Helpers ----------


class BridgeProcess:
    """Test client wrapping bin/pi-modal-bridge over NDJSON stdin/stdout."""

    def __init__(
        self,
        env_extra: dict[str, str] | None = None,
        use_method_key: bool = True,
    ) -> None:
        env = os.environ.copy()
        env["PI_MODAL_BACKEND"] = "local-exec"
        env["PI_MODAL_PYTHON"] = sys.executable
        if env_extra:
            env.update(env_extra)
        self.use_method_key = use_method_key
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
        self.output_events: dict[str, list[dict[str, Any]]] = {}
        self.state_events: list[dict[str, Any]] = []
        self._state_cv = threading.Condition()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("event") == "state":
                with self._state_cv:
                    self.state_events.append(msg)
                    self._state_cv.notify_all()
            elif msg.get("event") == "output":
                req_id = str(msg.get("id") or "")
                with self._lock:
                    self.output_events.setdefault(req_id, []).append(msg)
            else:
                req_id = str(msg.get("id") or "")
                with self._lock:
                    q = self._responses.get(req_id)
                if q is not None:
                    q.put(msg)

    def send(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        req_id: str | None = None,
    ) -> tuple[str, queue.Queue[dict[str, Any]]]:
        with self._lock:
            if req_id is None:
                req_id = f"req-{self._next_id}"
                self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue()
            self._responses[req_id] = q
            self.output_events.setdefault(req_id, [])
        key = "method" if self.use_method_key else "op"
        payload = {"id": req_id, key: op, "params": params or {}}
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        return req_id, q

    def call(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        req_id, q = self.send(op, params)
        resp = q.get(timeout=timeout)
        with self._lock:
            self._responses.pop(req_id, None)
        return resp

    def wait_for_state(self, state: str, timeout: float = 8.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._state_cv:
            while True:
                for ev in reversed(self.state_events):
                    if ev.get("state") == state:
                        return ev
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for state={state!r}; got {self.state_events}"
                    )
                self._state_cv.wait(timeout=remaining)

    def close(self) -> None:
        with contextlib.suppress(OSError, RuntimeError, TimeoutError, queue.Empty):
            self.call("stop", {}, timeout=5.0)
        if self.proc.stdin:
            with contextlib.suppress(OSError):
                self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2.0)


@pytest.fixture
def isolated_env(tmp_path: Path) -> dict[str, str]:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    return {
        "PI_CODING_AGENT_DIR": str(agent_dir),
    }


@pytest.fixture
def bridge(isolated_env: dict[str, str]):
    bp = BridgeProcess(env_extra=isolated_env, use_method_key=True)
    try:
        yield bp
    finally:
        bp.close()


# ---------- Security, path, and config trust boundary tests ----------


def test_home_and_root_guard(tmp_path: Path) -> None:
    home = Path.home().resolve()
    assert is_unsafe_sync_root(home, allow_home_dir_sync=False) is True
    assert is_unsafe_sync_root(home, allow_home_dir_sync=True) is False
    assert is_unsafe_sync_root(Path("/"), allow_home_dir_sync=False) is True
    assert is_unsafe_sync_root(Path("/"), allow_home_dir_sync=True) is True
    assert is_unsafe_sync_root(tmp_path, allow_home_dir_sync=False) is False


def test_secret_relpath_dotenv_rules() -> None:
    # Excluded by default
    assert is_secret_relpath(".env", sync_dot_env=False) is True
    assert is_secret_relpath(".env.local", sync_dot_env=False) is True
    assert is_secret_relpath("subdir/.env.production", sync_dot_env=False) is True
    # Safe templates are ALWAYS allowed
    assert is_secret_relpath(".env.example", sync_dot_env=False) is False
    assert is_secret_relpath(".env.sample", sync_dot_env=False) is False
    assert is_secret_relpath(".env.template", sync_dot_env=False) is False
    assert is_secret_relpath("nested/.env.example", sync_dot_env=False) is False
    # Opt-in allows .env*
    assert is_secret_relpath(".env", sync_dot_env=True) is False
    assert is_secret_relpath(".env.local", sync_dot_env=True) is False
    # Hard secrets remain blocked even when sync_dot_env=True
    assert is_secret_relpath(".dev.vars", sync_dot_env=True) is True
    assert is_secret_relpath(".npmrc", sync_dot_env=True) is True
    assert is_secret_relpath(".pypirc", sync_dot_env=True) is True
    assert is_secret_relpath("certs/server.pem", sync_dot_env=True) is True
    assert is_secret_relpath("keys/id_ed25519", sync_dot_env=True) is True


def test_validate_safe_relpath_blocks_traversal_and_symlink_escape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (ws / "escape_dir").symlink_to(outside)

    assert validate_safe_relpath(ws, "src/app.py") == (ws / "src" / "app.py").resolve()
    for bad in ("../outside/pwn.txt", "/etc/passwd", "escape_dir/pwn.txt", ".git/config", ""):
        with pytest.raises(RuntimeError):
            validate_safe_relpath(ws, bad)


def _make_tar_bytes(
    files: list[tuple[str, bytes]] | None = None,
    symlinks: list[tuple[str, str]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files or []:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, linkname in symlinks or []:
            sym = tarfile.TarInfo(name=name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = linkname
            tar.addfile(sym)
    return buf.getvalue()


def test_apply_sync_back_blocks_traversal_symlinks_and_secrets(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    outside_sentinel = outside / "do-not-delete.txt"
    outside_sentinel.write_text("safe\n", encoding="utf-8")

    # 1. Fail-closed on traversal delete path without mutating outside files.
    with pytest.raises(RuntimeError):
        apply_sync_back(ws, b"", ["../outside/do-not-delete.txt"], sync_dot_env=False)
    assert outside_sentinel.exists()

    # 2. Fail-closed on traversal tar member, absolute tar member, and escaping symlink
    # (pre-validation ensures good.txt in the same hostile archive is NOT written either).
    for hostile_tar in (
        _make_tar_bytes(files=[("good.txt", b"x"), ("../outside/evil.txt", b"nope")]),
        _make_tar_bytes(files=[("good.txt", b"x"), ("/etc/evil.txt", b"nope")]),
        _make_tar_bytes(
            files=[("good.txt", b"x")],
            symlinks=[("bad_link", "../../outside/secret.txt")],
        ),
    ):
        with pytest.raises(RuntimeError):
            apply_sync_back(ws, hostile_tar, [], sync_dot_env=False)
        assert not (ws / "good.txt").exists()
        assert not (outside / "evil.txt").exists()
        assert not (ws / "bad_link").exists()

    # 3. Clean archive with ./ prefix, safe in-workspace symlink, and .env (silently filtered)
    # vs .env.example (allowed) succeeds cleanly.
    clean_tar = _make_tar_bytes(
        files=[
            ("good.txt", b"hello\n"),
            ("./nested/ok.txt", b"ok\n"),
            (".env", b"SECRET=1\n"),
            (".env.example", b"EXAMPLE=1\n"),
        ],
        symlinks=[("good_link", "good.txt")],
    )
    changed, deleted = apply_sync_back(ws, clean_tar, [], sync_dot_env=False)
    assert "good.txt" in changed
    assert "nested/ok.txt" in changed
    assert ".env.example" in changed
    assert "good_link" in changed
    assert ".env" not in changed
    assert deleted == []
    assert (ws / "good.txt").read_text() == "hello\n"
    assert (ws / "nested" / "ok.txt").read_text() == "ok\n"
    assert (ws / ".env.example").read_text() == "EXAMPLE=1\n"
    assert not (ws / ".env").exists()


def test_project_modal_json_trust_boundary(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".pi").mkdir(parents=True)
    (project / ".pi" / "modal.json").write_text(
        json.dumps(
            {
                "cpu": 8,
                "memoryMb": 16384,
                "gpu": "L4",
                "allowHomeDirSync": True,
                "syncDotEnv": True,
                "workerModel": "anthropic/claude-sonnet-4-5",
                "ports": [8000, 8765],
                "volumes": {"/cache/pip": "pip-cache"},
                "image": {"apt": ["ffmpeg"], "pip": ["pytest"]},
            }
        ),
        encoding="utf-8",
    )

    cfg = load_project_modal_config(project)
    assert "allowHomeDirSync" not in cfg
    assert "syncDotEnv" not in cfg
    assert cfg["cpu"] == 8
    assert cfg["gpu"] == "L4"
    assert cfg["workerModel"] == "anthropic/claude-sonnet-4-5"

    cfg2, warnings = load_project_modal_config_with_warnings(project)
    assert "allowHomeDirSync" not in cfg2
    assert "syncDotEnv" not in cfg2
    assert len(warnings) == 2

    # Global config CAN set syncDotEnv, while project config cannot escalate it.
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "modal-backend.json").write_text(
        json.dumps({"syncDotEnv": False, "allowHomeDirSync": False, "cpu": 2}),
        encoding="utf-8",
    )
    runtime_cfg = resolve_worker_runtime_config(project, agent_dir)
    assert runtime_cfg["cpu"] == 8.0
    assert runtime_cfg["syncDotEnv"] is False
    assert runtime_cfg["allowHomeDirSync"] is False


# ---------- Image builder & volume validation ----------


class _FakeImage:
    def __init__(self, calls: list[tuple[str, Any]]) -> None:
        self.calls = calls

    def apt_install(self, *pkgs: str) -> _FakeImage:
        self.calls.append(("apt_install", list(pkgs)))
        return self

    def pip_install(self, *pkgs: str) -> _FakeImage:
        self.calls.append(("pip_install", list(pkgs)))
        return self

    def run_commands(self, *cmds: str) -> _FakeImage:
        self.calls.append(("run_commands", list(cmds)))
        return self

    def env(self, mapping: dict[str, str]) -> _FakeImage:
        self.calls.append(("env", dict(mapping)))
        return self


class _FakeModal:
    def __init__(self) -> None:
        self.image_calls: list[tuple[str, Any]] = []
        self.volume_calls: list[tuple[str, bool]] = []

        outer = self

        class Image:
            @staticmethod
            def debian_slim(python_version: str = "3.12") -> _FakeImage:
                outer.image_calls.append(("debian_slim", python_version))
                return _FakeImage(outer.image_calls)

        class Volume:
            @staticmethod
            def from_name(name: str, create_if_missing: bool = False) -> str:
                outer.volume_calls.append((name, create_if_missing))
                return f"vol:{name}"

        self.Image = Image
        self.Volume = Volume


def test_build_modal_image_deterministic_layers() -> None:
    fake_modal = _FakeModal()
    base_spec = ImageSpec(pi_version="1.7.0")
    build_modal_image(fake_modal, base_spec)
    # Empty apt/pip/npm/commands/env should not add extra layers beyond base setup
    call_names = [name for name, _ in fake_modal.image_calls]
    assert call_names == ["debian_slim", "apt_install", "run_commands"]
    assert any("@earendil-works/pi-coding-agent@1.7.0" in c for c in fake_modal.image_calls[2][1])

    fake_modal2 = _FakeModal()
    custom_spec = ImageSpec(
        apt=["ffmpeg", "libgl1"],
        pip=["torch", "numpy"],
        npm=["typescript"],
        commands=["echo ready"],
        env={"FOO": "bar"},
        pi_version="1.7.0",
    )
    build_modal_image(fake_modal2, custom_spec)
    names2 = [name for name, _ in fake_modal2.image_calls]
    assert names2 == [
        "debian_slim",
        "apt_install",
        "run_commands",
        "apt_install",
        "pip_install",
        "run_commands",
        "run_commands",
        "env",
    ]
    assert fake_modal2.image_calls[3] == ("apt_install", ["ffmpeg", "libgl1"])
    assert fake_modal2.image_calls[4] == ("pip_install", ["torch", "numpy"])
    assert fake_modal2.image_calls[5] == ("run_commands", ["npm install -g typescript"])
    assert fake_modal2.image_calls[6] == ("run_commands", ["echo ready"])
    assert fake_modal2.image_calls[7] == ("env", {"FOO": "bar"})


def test_volume_validation_and_resolution() -> None:
    fake_modal = _FakeModal()
    resolved = resolve_volumes(fake_modal, {"/cache/pip": "my-pip-cache", "hf-cache": "/cache/hf"})
    assert resolved == {
        "/cache/pip": "vol:my-pip-cache",
        "/cache/hf": "vol:hf-cache",
    }
    assert ("my-pip-cache", True) in fake_modal.volume_calls
    assert ("hf-cache", True) in fake_modal.volume_calls

    for forbidden in ["/", "/workspace", "/workspace/sub", "/tmp", "/tmp/pi-sync-git", "relative/dir", "/a/../b"]:
        with pytest.raises(ValueError):
            validate_mount_path(forbidden)

    assert normalize_ports([8765, "3000", 8765]) == [3000, 8765]
    with pytest.raises(ValueError):
        normalize_ports([70000])
    assert normalize_volume_map({"/data": "dataset-v1"}) == {"/data": "dataset-v1"}


# ---------- Generic multi-user cloud provider resolver ----------


def test_loopback_url_detection() -> None:
    assert is_local_or_loopback_url("http://localhost:8080/v1") is True
    assert is_local_or_loopback_url("http://127.0.0.1:20128/v1") is True
    assert is_local_or_loopback_url("http://[::1]:11434/v1") is True
    assert is_local_or_loopback_url("http://0.0.0.0:3000") is True
    assert is_local_or_loopback_url("http://macbook.local:8000") is True
    assert is_local_or_loopback_url("https://api.anthropic.com/v1") is False
    assert is_local_or_loopback_url("https://openrouter.ai/api/v1") is False


def test_resolve_pi_cloud_config_filters_loopback_and_honors_precedence(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    project = tmp_path / "project"
    (project / ".pi").mkdir(parents=True)

    # User's default is a localhost proxy, while another provider is cloud-reachable.
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "local-proxy", "defaultModel": "local-fast"}),
        encoding="utf-8",
    )
    (agent_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local-proxy": {
                        "baseUrl": "http://127.0.0.1:20128/v1",
                        "apiKey": "local-key",
                        "models": [{"id": "local-fast"}],
                    },
                    "cloud-acme": {
                        "baseUrl": "https://api.acme-llm.example/v1",
                        "apiKey": "acme-secret-key",
                        "models": [{"id": "acme-coder-1"}, {"id": "acme-coder-2"}],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "auth.json").write_text(
        json.dumps({"openrouter": {"type": "api_key", "key": "or-secret"}}),
        encoding="utf-8",
    )

    # 1. Default provider is loopback -> skips local-proxy, picks authenticated cloud provider.
    cfg = resolve_pi_cloud_config(cwd=project, agent_dir=agent_dir, env={})
    assert cfg["provider"] in {"openrouter", "cloud-acme"}
    assert "local-proxy" not in cfg["available_providers"]
    assert "local-proxy" not in cfg["remote_models"].get("providers", {})

    # 2. Project .pi/modal.json workerModel overrides fallback selection.
    (project / ".pi" / "modal.json").write_text(
        json.dumps({"workerModel": "cloud-acme/acme-coder-2"}),
        encoding="utf-8",
    )
    cfg_proj = resolve_pi_cloud_config(cwd=project, agent_dir=agent_dir, env={})
    assert cfg_proj["provider"] == "cloud-acme"
    assert cfg_proj["model"] == "acme-coder-2"

    # 3. Env PI_MODAL_PROVIDER / PI_MODAL_MODEL overrides .pi/modal.json.
    cfg_env = resolve_pi_cloud_config(
        cwd=project,
        agent_dir=agent_dir,
        env={
            "PI_MODAL_PROVIDER": "anthropic",
            "PI_MODAL_MODEL": "claude-sonnet-4-5",
            "ANTHROPIC_API_KEY": "sk-ant-test",
        },
    )
    assert cfg_env["provider"] == "anthropic"
    assert cfg_env["model"] == "claude-sonnet-4-5"
    assert cfg_env["remote_auth"]["anthropic"]["key"] == "sk-ant-test"

    # 4. Env-only cloud provider (empty agent dir) works out of the box!
    empty_agent = tmp_path / "empty-agent"
    empty_agent.mkdir()
    cfg_key_only = resolve_pi_cloud_config(
        cwd=tmp_path,
        agent_dir=empty_agent,
        env={"OPENAI_API_KEY": "sk-openai-test"},
    )
    assert cfg_key_only["provider"] == "openai"
    assert cfg_key_only["model"] == "gpt-4.1"
    assert cfg_key_only["remote_auth"]["openai"]["key"] == "sk-openai-test"

    # 5. Zero cloud providers raises clear error.
    with pytest.raises(RuntimeError, match="No cloud-reachable LLM provider"):
        resolve_pi_cloud_config(cwd=tmp_path, agent_dir=empty_agent, env={})


def test_resolve_pi_agent_dir_env_override(tmp_path: Path) -> None:
    custom = tmp_path / "custom-pi"
    assert resolve_pi_agent_dir({"PI_CODING_AGENT_DIR": str(custom)}) == custom.resolve()


# ---------- CLI wrappers (--version, --doctor --json) ----------


def test_cli_wrappers_version_and_doctor_json(tmp_path: Path) -> None:
    assert os.access(BRIDGE_BIN, os.X_OK)
    assert os.access(WORKER_BIN, os.X_OK)

    env = os.environ.copy()
    env["PI_MODAL_PYTHON"] = sys.executable
    env["PI_CODING_AGENT_DIR"] = str(tmp_path / "agent")
    env["OPENAI_API_KEY"] = "sk-test-doctor"

    for binary, name in [(BRIDGE_BIN, "pi-modal-bridge"), (WORKER_BIN, "pi-modal-worker")]:
        ver = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert ver.stdout.strip().startswith(name)

        doc = subprocess.run(
            [str(binary), "--doctor", "--json", "--allow-unauthed"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        data = json.loads(doc.stdout)
        assert set(data.keys()) == {
            "ok",
            "python",
            "piVersion",
            "modalSdk",
            "modalAuth",
            "cloudProvider",
        }
        assert data["cloudProvider"]["ok"] is True
        assert data["cloudProvider"]["provider"] == "openai"
        if data["modalSdk"]["ok"]:
            assert doc.returncode == 0


# ---------- Bridge RPC E2E (local-exec) ----------


def test_bridge_delta_sync_and_dotenv_isolation(bridge: BridgeProcess, tmp_path: Path) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    (ws / "hello.txt").write_text("v1\n", encoding="utf-8")
    (ws / "remove_me.txt").write_text("bye\n", encoding="utf-8")
    (ws / ".env").write_text("TOP_SECRET=do-not-sync\n", encoding="utf-8")
    (ws / ".env.example").write_text("API_KEY=changeme\n", encoding="utf-8")

    cfg_resp = bridge.call(
        "configure",
        {
            "cwd": str(ws),
            "mode": "bash",
            "cpu": 2,
            "memoryMb": 2048,
            "idleTimeoutSec": 60,
            "syncDotEnv": False,
        },
    )
    assert cfg_resp["ok"] is True
    assert cfg_resp["result"]["state"] == "cold"

    # Initial seed + exec: verify hello.txt and .env.example exist, .env does NOT.
    exec_resp = bridge.call(
        "exec_bash",
        {
            "command": (
                "cat /workspace/hello.txt && "
                "test -f /workspace/.env.example && "
                "test ! -e /workspace/.env && "
                "echo remote-v2 > /workspace/remote_created.txt && "
                "rm /workspace/remove_me.txt"
            ),
            "cwd": "/workspace",
            "syncPush": True,
            "syncPull": True,
        },
    )
    assert exec_resp["ok"] is True
    assert exec_resp["result"]["exitCode"] == 0
    assert exec_resp["result"]["pulledChanges"] >= 2
    assert (ws / "remote_created.txt").read_text().strip() == "remote-v2"
    assert not (ws / "remove_me.txt").exists()
    # Host .env remains untouched.
    assert (ws / ".env").read_text().strip() == "TOP_SECRET=do-not-sync"

    # Host delta push: edit hello.txt locally and verify container receives update.
    time.sleep(0.02)
    (ws / "hello.txt").write_text("v2-from-host\n", encoding="utf-8")
    req_id, q = bridge.send(
        "exec_bash",
        {
            "command": "cat /workspace/hello.txt",
            "cwd": "/workspace",
            "syncPush": True,
            "syncPull": False,
        },
    )
    resp2 = q.get(timeout=10.0)
    assert resp2["ok"] is True
    assert resp2["result"]["pushedChanges"] == 1
    streamed = "".join(ev.get("data", "") for ev in bridge.output_events.get(req_id, []))
    assert "v2-from-host" in streamed


def test_bridge_home_guard_refuses_sync_but_allows_full_empty_workspace(
    bridge: BridgeProcess,
) -> None:
    home = Path.home().resolve()
    cfg = bridge.call(
        "configure",
        {"cwd": str(home), "mode": "full", "allowHomeDirSync": False, "idleTimeoutSec": 60},
    )
    assert cfg["ok"] is True
    assert cfg["result"]["unsafeRoot"] is True

    # sync_push must be refused on $HOME
    push = bridge.call("sync_push", {})
    assert push["ok"] is False
    assert "Refusing to sync" in push["error"]

    # Full-mode exec without sync succeeds with an isolated empty /workspace and a warning
    res = bridge.call(
        "exec_bash",
        {"command": "ls -A /workspace | wc -l", "cwd": "/workspace", "syncPush": False, "syncPull": False},
    )
    assert res["ok"] is True
    assert res["result"]["exitCode"] == 0
    assert any("Skipped seeding $HOME" in w for w in res["result"]["warnings"])


def test_bridge_fs_ops(bridge: BridgeProcess, tmp_path: Path) -> None:
    ws = tmp_path / "fs-proj"
    ws.mkdir()
    (ws / "alpha.txt").write_text("line1 foo\nline2 bar\nline3 foo again\n", encoding="utf-8")

    assert bridge.call("configure", {"cwd": str(ws), "mode": "full"})["ok"] is True

    # write + mkdir + read
    assert bridge.call("fs_op", {"op": "mkdir", "path": "/workspace/sub"})["ok"] is True
    content_b64 = base64.b64encode(b"hello remote\n").decode("ascii")
    assert (
        bridge.call(
            "fs_op",
            {"op": "write", "path": "/workspace/sub/note.txt", "contentB64": content_b64},
        )["ok"]
        is True
    )
    read_res = bridge.call("fs_op", {"op": "read", "path": "/workspace/sub/note.txt"})
    assert read_res["ok"] is True
    assert base64.b64decode(read_res["result"]["contentB64"]) == b"hello remote\n"

    # access (both mode="rw" and missing file)
    assert (
        bridge.call("fs_op", {"op": "access", "path": "/workspace/sub/note.txt", "mode": "rw"})["ok"]
        is True
    )
    assert (
        bridge.call("fs_op", {"op": "access", "path": "/workspace/nope.txt", "mode": "r"})["ok"]
        is False
    )

    # ls
    ls_res = bridge.call("fs_op", {"op": "ls", "path": "/workspace"})
    assert ls_res["ok"] is True
    assert ls_res["result"]["isDirectory"] is True
    assert "alpha.txt" in ls_res["result"]["entries"]
    assert "sub" in ls_res["result"]["entries"]

    # find
    find_res = bridge.call("fs_op", {"op": "find", "searchPath": "/workspace", "pattern": "*.txt"})
    assert find_res["ok"] is True
    assert "alpha.txt" in find_res["result"]["results"]
    assert "sub/note.txt" in find_res["result"]["results"]

    # grep (returns both lines array and output string)
    grep_res = bridge.call(
        "fs_op",
        {"op": "grep", "searchPath": "/workspace", "pattern": "foo", "limit": 10},
    )
    assert grep_res["ok"] is True
    assert grep_res["result"]["matchCount"] == 2
    assert len(grep_res["result"]["lines"]) == 2
    assert "alpha.txt:1: line1 foo" in grep_res["result"]["lines"]


def test_bridge_cancel_sigterm_under_2s(bridge: BridgeProcess, tmp_path: Path) -> None:
    ws = tmp_path / "cancel-proj"
    ws.mkdir()
    assert bridge.call("configure", {"cwd": str(ws), "mode": "full"})["ok"] is True
    # Pre-warm sandbox so timing measures cancel latency, not initial seed.
    assert bridge.call("exec_bash", {"command": "true", "cwd": "/workspace"})["ok"] is True

    req_id, q = bridge.send(
        "exec_bash",
        {"command": "echo started; sleep 30", "cwd": "/workspace"},
    )
    # Wait briefly until "started" appears on stdout so sleep is definitely running.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if any("started" in ev.get("data", "") for ev in bridge.output_events.get(req_id, [])):
            break
        time.sleep(0.02)

    t0 = time.monotonic()
    cancel_resp = bridge.call("cancel", {"targetId": req_id})
    exec_resp = q.get(timeout=5.0)
    elapsed = time.monotonic() - t0

    assert cancel_resp["ok"] is True
    assert cancel_resp["result"]["cancelled"] is True
    assert exec_resp["ok"] is True
    assert exec_resp["result"]["cancelled"] is True
    assert exec_resp["result"]["exitCode"] != 0
    assert elapsed < 2.0


def test_bridge_auto_hibernate_and_resume(bridge: BridgeProcess, tmp_path: Path) -> None:
    ws = tmp_path / "hib-proj"
    ws.mkdir()
    assert (
        bridge.call("configure", {"cwd": str(ws), "mode": "full", "idleTimeoutSec": 2})["ok"]
        is True
    )

    res = bridge.call(
        "exec_bash",
        {"command": "echo persisted-data > /workspace/state.txt", "cwd": "/workspace"},
    )
    assert res["ok"] is True

    # Wait for automatic hibernation after 2s idle window.
    hib_ev = bridge.wait_for_state("hibernated", timeout=6.0)
    assert hib_ev["snapshotImageId"]

    st = bridge.call("status", {})["result"]
    assert st["state"] == "hibernated"
    assert st["snapshotImageId"]

    # Next command transparently resumes from snapshot with state.txt intact.
    req_id, q = bridge.send(
        "exec_bash",
        {"command": "cat /workspace/state.txt", "cwd": "/workspace"},
    )
    res2 = q.get(timeout=10.0)
    assert res2["ok"] is True
    assert res2["result"]["exitCode"] == 0
    out = "".join(ev.get("data", "") for ev in bridge.output_events.get(req_id, []))
    assert "persisted-data" in out


def test_bridge_reconfigure_hotswap_scale_gpu_tunnels_volumes(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "hotswap-proj"
    ws.mkdir()
    (ws / "seed.txt").write_text("from-seed\n", encoding="utf-8")

    assert (
        bridge.call(
            "configure",
            {
                "cwd": str(ws),
                "mode": "full",
                "cpu": 2,
                "memoryMb": 4096,
                "idleTimeoutSec": 60,
                "volumes": {"/cache/data": "my-cache-vol"},
            },
        )["ok"]
        is True
    )

    # Boot sandbox and write to both /workspace and mounted mock volume /cache/data.
    r1 = bridge.call(
        "exec_bash",
        {
            "command": (
                "echo ws-persisted > /workspace/persisted.txt && "
                "echo vol-persisted > /cache/data/item.txt"
            ),
            "cwd": "/workspace",
        },
    )
    assert r1["ok"] is True
    st1 = bridge.call("status", {})["result"]
    sb1 = st1["sandboxId"]
    assert sb1 is not None
    assert st1["tunnels"] == {}

    # Reconfigure while running -> snapshot hot-swap with new CPU, GPU, and port tunnel.
    rec = bridge.call(
        "reconfigure",
        {
            "cpu": 8,
            "memoryMb": 16384,
            "gpu": "T4",
            "ports": [8765],
            "volumes": {"/cache/data": "my-cache-vol"},
        },
    )
    assert rec["ok"] is True
    res = rec["result"]
    assert res["hotSwapped"] is True
    assert res["state"] == "running"
    assert res["sandboxId"] != sb1
    assert res["cpu"] == 8.0
    assert res["memoryMb"] == 16384
    assert res["gpu"] == "T4"
    assert res["ports"] == [8765]
    assert res["tunnels"] == {"8765": "https://mock-8765.modal.host"}

    # Verify tunnel_list returns the active mock tunnel.
    tl = bridge.call("tunnel_list", {})
    assert tl["ok"] is True
    assert tl["result"] == {"ports": [8765], "tunnels": {"8765": "https://mock-8765.modal.host"}}

    # Verify BOTH /workspace file and persistent volume survived hot-swap.
    req_id, q = bridge.send(
        "exec_bash",
        {"command": "cat /workspace/persisted.txt /cache/data/item.txt", "cwd": "/workspace"},
    )
    r2 = q.get(timeout=10.0)
    assert r2["ok"] is True
    out = "".join(ev.get("data", "") for ev in bridge.output_events.get(req_id, []))
    assert "ws-persisted" in out
    assert "vol-persisted" in out

    # Verify stop(pull=True) pulls workspace edits back to host.
    stop_res = bridge.call("stop", {"pull": True})
    assert stop_res["ok"] is True
    assert stop_res["result"]["state"] == "cold"
    assert (ws / "persisted.txt").read_text().strip() == "ws-persisted"


def test_bridge_accepts_legacy_op_key(isolated_env: dict[str, str], tmp_path: Path) -> None:
    bp = BridgeProcess(env_extra=isolated_env, use_method_key=False)
    try:
        resp = bp.call("configure", {"cwd": str(tmp_path), "mode": "off"})
        assert resp["ok"] is True
        assert resp["result"]["mode"] == "off"
    finally:
        bp.close()


# ---------- Worker offline E2E (local-exec) ----------


def test_worker_local_exec_e2e_sync_and_dotenv_isolation(tmp_path: Path) -> None:
    ws = tmp_path / "worker-repo"
    ws.mkdir()
    (ws / "keep.txt").write_text("old\n", encoding="utf-8")
    (ws / "delete_me.txt").write_text("gone\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=must-not-upload\n", encoding="utf-8")

    # Fake `pi` CLI script run inside local-exec sandbox
    fake_pi = tmp_path / "fake-pi.sh"
    fake_pi.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "PROMPT=$(cat)\n"
        'test ! -e ".env"\n'
        'echo "updated" > keep.txt\n'
        'echo "added: $PROMPT" > created.txt\n'
        "rm -f delete_me.txt\n"
        'echo "WORKER_OK"\n',
        encoding="utf-8",
    )
    fake_pi.chmod(fake_pi.stat().st_mode | stat.S_IXUSR)

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    env = os.environ.copy()
    env["PI_MODAL_PYTHON"] = sys.executable
    env["PI_MODAL_BACKEND"] = "local-exec"
    env["PI_MODAL_PI_CMD"] = str(fake_pi)
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    env["ANTHROPIC_API_KEY"] = "sk-ant-offline-test"

    proc = subprocess.run(
        [str(WORKER_BIN)],
        input="make edits",
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "WORKER_OK" in proc.stdout
    assert (ws / "keep.txt").read_text().strip() == "updated"
    assert (ws / "created.txt").read_text().strip() == "added: make edits"
    assert not (ws / "delete_me.txt").exists()
    assert (ws / ".env").read_text().strip() == "SECRET=must-not-upload"


def test_build_workspace_tar_gz_excludes_secrets_and_git(tmp_path: Path) -> None:
    ws = tmp_path / "tar-repo"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (ws / ".env").write_text("SECRET=1\n")
    (ws / ".env.example").write_text("PUBLIC=1\n")
    (ws / "app.py").write_text("print(1)\n")

    raw, count = build_workspace_tar_gz(ws, max_mb=10, sync_dot_env=False)
    assert count == 2
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        names = set(tar.getnames())
    assert names == {"app.py", ".env.example"}
