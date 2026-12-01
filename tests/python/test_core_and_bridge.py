"""Comprehensive offline pytest suite for pi-modal Python core, bridge, and worker."""

from __future__ import annotations

import base64
import contextlib
import inspect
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

import bridge as bridge_mod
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

    def output_text(self, req_id: str) -> str:
        with self._lock:
            events = list(self.output_events.get(req_id, []))
        parts: list[str] = []
        for ev in events:
            if ev.get("dataB64") is not None:
                parts.append(base64.b64decode(ev["dataB64"]).decode("utf-8", errors="replace"))
            elif ev.get("data") is not None:
                parts.append(str(ev["data"]))
        return "".join(parts)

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

    supports_trust = "trusted_project" in inspect.signature(load_project_modal_config).parameters
    if supports_trust:
        untrusted_cfg = load_project_modal_config(project)
        assert "allowHomeDirSync" not in untrusted_cfg
        assert "syncDotEnv" not in untrusted_cfg
        assert "cpu" not in untrusted_cfg
        assert "gpu" not in untrusted_cfg
        assert "workerModel" not in untrusted_cfg

        cfg = load_project_modal_config(project, trusted_project=True)
    else:
        cfg = load_project_modal_config(project)
    assert "allowHomeDirSync" not in cfg
    assert "syncDotEnv" not in cfg
    assert cfg["cpu"] == 8
    assert cfg["gpu"] == "L4"
    assert cfg["workerModel"] == "anthropic/claude-sonnet-4-5"

    if supports_trust:
        cfg2, warnings = load_project_modal_config_with_warnings(project, trusted_project=True)
    else:
        cfg2, warnings = load_project_modal_config_with_warnings(project)
    assert "allowHomeDirSync" not in cfg2
    assert "syncDotEnv" not in cfg2
    assert len(warnings) == 2

    # Global config CAN set syncDotEnv, while project config cannot escalate it.
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    global_cfg: dict[str, Any] = {"syncDotEnv": False, "allowHomeDirSync": False, "cpu": 2}
    if supports_trust:
        global_cfg["trustedProjects"] = [str(project.resolve())]
    (agent_dir / "modal-backend.json").write_text(
        json.dumps(global_cfg),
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

    # 2. Project .pi/modal.json workerModel overrides fallback selection (when trusted).
    (project / ".pi" / "modal.json").write_text(
        json.dumps({"workerModel": "cloud-acme/acme-coder-2"}),
        encoding="utf-8",
    )
    if "trusted_project" in inspect.signature(resolve_pi_cloud_config).parameters:
        cfg_proj = resolve_pi_cloud_config(
            cwd=project, agent_dir=agent_dir, env={}, trusted_project=True
        )
    else:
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
    streamed = bridge.output_text(req_id)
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
        if "started" in bridge.output_text(req_id):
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
    out = bridge.output_text(req_id)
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
    out = bridge.output_text(req_id)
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


# ---------- Audit hardening tests (bridge) ----------


def _make_inproc_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[bridge_mod.ModalBridge, list[dict[str, Any]]]:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("PI_MODAL_BACKEND", "local-exec")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    emitted: list[dict[str, Any]] = []
    br = bridge_mod.ModalBridge()
    br.emit = emitted.append  # type: ignore[method-assign]
    return br, emitted


def test_two_phase_pull_preserves_remote_diff_on_host_apply_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = tmp_path / "two-phase-proj"
    ws.mkdir()
    (ws / "seed.txt").write_text("initial\n", encoding="utf-8")

    br, _emitted = _make_inproc_bridge(monkeypatch, tmp_path)
    try:
        br.handle_configure({"cwd": str(ws), "mode": "bash", "idleTimeoutSec": 60})
        res = br.handle_exec_bash(
            "exec-1",
            {
                "command": "echo remote-edit > /workspace/remote_only.txt",
                "cwd": "/workspace",
                "syncPush": True,
                "syncPull": False,
            },
        )
        assert res["exitCode"] == 0
        assert not (ws / "remote_only.txt").exists()

        # Phase 1 succeeds remotely, host apply_sync_back fails -> remote HEAD must NOT commit.
        real_apply = bridge_mod.apply_sync_back

        def _boom(*_args: Any, **_kwargs: Any) -> tuple[list[str], list[str]]:
            raise RuntimeError("simulated host apply failure")

        monkeypatch.setattr(bridge_mod, "apply_sync_back", _boom)
        with pytest.raises(RuntimeError, match="simulated host apply failure"):
            br.handle_sync_pull({})

        assert not (ws / "remote_only.txt").exists()
        assert br.backend is not None
        rc, out, err = br.backend.run_exec(
            [
                "git",
                f"--git-dir={br.backend.tmp_dir}/pi-sync-git",
                f"--work-tree={br.backend.workspace_dir}",
                "status",
                "--porcelain",
            ]
        )
        assert rc == 0, err.decode("utf-8", errors="replace")
        assert "remote_only.txt" in out.decode("utf-8", errors="replace")

        # Restore apply_sync_back -> retry sync_pull retrieves the uncommitted diff and commits it.
        monkeypatch.setattr(bridge_mod, "apply_sync_back", real_apply)
        pulled = br.handle_sync_pull({})
        assert pulled["pulled"] >= 1
        assert (ws / "remote_only.txt").read_text(encoding="utf-8").strip() == "remote-edit"

        # Subsequent pull sees clean remote HEAD (phase 2 commit landed).
        pulled_again = br.handle_sync_pull({})
        assert pulled_again["pulledChanges"] == 0
    finally:
        br.shutdown()


def test_pull_remote_delta_enforces_max_archive_mb_and_excludes_walk_dirs(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "exclude-and-cap-proj"
    ws.mkdir()
    # Minimal .gitignore that intentionally does NOT mention node_modules or .venv.
    (ws / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (ws / "app.py").write_text("print('ok')\n", encoding="utf-8")

    assert (
        bridge.call(
            "configure",
            {"cwd": str(ws), "mode": "bash", "idleTimeoutSec": 60, "maxArchiveMb": 1},
        )["ok"]
        is True
    )

    # Even with a minimal .gitignore, EXCLUDED_WALK_DIRS (node_modules/.venv) must not be pulled.
    res = bridge.call(
        "exec_bash",
        {
            "command": (
                "mkdir -p /workspace/node_modules/pkg /workspace/.venv/lib && "
                "echo junk > /workspace/node_modules/pkg/index.js && "
                "echo venvjunk > /workspace/.venv/lib/x.py && "
                "echo kept > /workspace/real_output.txt"
            ),
            "cwd": "/workspace",
            "syncPush": True,
            "syncPull": True,
        },
    )
    assert res["ok"] is True
    assert (ws / "real_output.txt").read_text(encoding="utf-8").strip() == "kept"
    assert not (ws / "node_modules").exists()
    assert not (ws / ".venv").exists()

    # Create a 2 MiB incompressible file remotely -> pull fails cleanly on maxArchiveMb=1.
    big_res = bridge.call(
        "exec_bash",
        {
            "command": (
                "python3 -c 'import os; "
                "open(\"/workspace/big.bin\", \"wb\").write(os.urandom(2 * 1024 * 1024))'"
            ),
            "cwd": "/workspace",
            "syncPush": False,
            "syncPull": False,
        },
    )
    assert big_res["ok"] is True

    pull_fail = bridge.call("sync_pull", {})
    assert pull_fail["ok"] is False
    assert "maxArchiveMb" in pull_fail["error"]
    assert not (ws / "big.bin").exists()


def test_concurrent_synced_exec_bash_serialized_without_interleaving(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "concurrent-sync-proj"
    ws.mkdir()
    (ws / "shared.txt").write_text("initial\n", encoding="utf-8")

    assert bridge.call("configure", {"cwd": str(ws), "mode": "bash", "idleTimeoutSec": 60})["ok"]
    # Pre-warm sandbox so both calls race directly on exec_bash.
    assert bridge.call("exec_bash", {"command": "true", "cwd": "/workspace"})["ok"]

    # Call 1 writes an intermediate partial state, sleeps, then writes final state.
    # Call 2 starts shortly after and inspects /workspace/shared.txt; if serialized, Call 2
    # must NEVER observe or pull "PARTIAL_WIP".
    req1, q1 = bridge.send(
        "exec_bash",
        {
            "command": (
                "echo PARTIAL_WIP > /workspace/shared.txt && "
                "sleep 0.35 && "
                "echo FINAL_V1 > /workspace/shared.txt"
            ),
            "cwd": "/workspace",
            "syncPush": True,
            "syncPull": True,
        },
    )
    time.sleep(0.05)
    req2, q2 = bridge.send(
        "exec_bash",
        {
            "command": "cat /workspace/shared.txt && echo CALL2_OK > /workspace/call2.txt",
            "cwd": "/workspace",
            "syncPush": True,
            "syncPull": True,
        },
    )

    resp1 = q1.get(timeout=15.0)
    resp2 = q2.get(timeout=15.0)
    assert resp1["ok"] is True
    assert resp2["ok"] is True
    assert resp1["result"]["exitCode"] == 0
    assert resp2["result"]["exitCode"] == 0

    call2_stdout = bridge.output_text(req2)
    assert "PARTIAL_WIP" not in call2_stdout
    assert "FINAL_V1" in call2_stdout
    assert (ws / "shared.txt").read_text(encoding="utf-8").strip() == "FINAL_V1"
    assert (ws / "call2.txt").read_text(encoding="utf-8").strip() == "CALL2_OK"
    assert req1 != req2


def test_reconfigure_failure_rolls_back_config_and_next_exec_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = tmp_path / "reconf-rollback-proj"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")

    br, _emitted = _make_inproc_bridge(monkeypatch, tmp_path)
    try:
        br.handle_configure(
            {"cwd": str(ws), "mode": "full", "cpu": 2, "memoryMb": 2048, "idleTimeoutSec": 60}
        )
        r1 = br.handle_exec_bash(
            "exec-init",
            {"command": "echo kept-across-rollback > /workspace/kept.txt", "cwd": "/workspace"},
        )
        assert r1["exitCode"] == 0
        assert br.state == "running"

        # Case 1: snapshot_and_terminate fails -> rolls back config and keeps running sandbox.
        assert br.backend is not None
        orig_snap = br.backend.snapshot_and_terminate

        def _snap_fail() -> str:
            raise RuntimeError("snapshot api timeout")

        monkeypatch.setattr(br.backend, "snapshot_and_terminate", _snap_fail)
        with pytest.raises(RuntimeError, match="snapshot api timeout"):
            br.handle_reconfigure({"cpu": 8, "gpu": "H1000"})
        assert br.config["cpu"] == 2.0
        assert br.config["gpu"] is None
        assert br.state == "running"
        monkeypatch.setattr(br.backend, "snapshot_and_terminate", orig_snap)

        # Case 2: new backend.start() fails on bad GPU -> rolls back config cleanly and
        # the subsequent exec_bash boots from snapshot with rolled-back valid config.
        orig_start = bridge_mod.LocalExecBackend.start

        def _fail_bad_gpu(
            self: bridge_mod.LocalExecBackend, snapshot_image_id: str | None = None
        ) -> str:
            if self.config.get("gpu") == "H1000":
                raise RuntimeError("unknown GPU spec H1000")
            return orig_start(self, snapshot_image_id=snapshot_image_id)

        monkeypatch.setattr(bridge_mod.LocalExecBackend, "start", _fail_bad_gpu)
        with pytest.raises(RuntimeError, match="unknown GPU spec H1000"):
            br.handle_reconfigure({"cpu": 8, "gpu": "H1000"})

        assert br.config["cpu"] == 2.0
        assert br.config["gpu"] is None
        assert br.state == "hibernated"

        # Next exec_bash succeeds cleanly using rolled-back config and preserved snapshot.
        chunks: list[bytes] = []
        orig_emit = br.emit

        def _capture(ev: dict[str, Any]) -> None:
            orig_emit(ev)
            if ev.get("event") == "output" and ev.get("dataB64"):
                chunks.append(base64.b64decode(ev["dataB64"]))

        br.emit = _capture  # type: ignore[method-assign]
        r2 = br.handle_exec_bash(
            "exec-after-rollback",
            {"command": "cat /workspace/kept.txt", "cwd": "/workspace"},
        )
        assert r2["exitCode"] == 0
        assert b"kept-across-rollback" in b"".join(chunks)
        assert br.state == "running"
        assert br.handle_status({})["cpu"] == 2.0
        assert br.handle_status({})["gpu"] is None
    finally:
        br.shutdown()


def test_reconfigure_image_change_on_running_sandbox_rejected_cleanly(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "img-reconf-proj"
    ws.mkdir()
    assert bridge.call("configure", {"cwd": str(ws), "mode": "full", "idleTimeoutSec": 60})["ok"]
    boot = bridge.call(
        "exec_bash",
        {"command": "echo still-alive > /workspace/alive.txt", "cwd": "/workspace"},
    )
    assert boot["ok"] is True
    before = bridge.call("status", {})["result"]
    assert before["state"] == "running"
    sb_id = before["sandboxId"]

    rec = bridge.call("reconfigure", {"image": {"pip": ["numpy"]}})
    assert rec["ok"] is False
    assert "Image changes cannot be hot-swapped" in rec["error"]

    # Running sandbox must be untouched and still usable.
    after = bridge.call("status", {})["result"]
    assert after["state"] == "running"
    assert after["sandboxId"] == sb_id

    req_id, q = bridge.send(
        "exec_bash", {"command": "cat /workspace/alive.txt", "cwd": "/workspace"}
    )
    check = q.get(timeout=10.0)
    assert check["ok"] is True
    assert "still-alive" in bridge.output_text(req_id)

    # Once stopped, changing image succeeds.
    assert bridge.call("stop", {})["ok"] is True
    rec_cold = bridge.call("reconfigure", {"image": {"pip": ["numpy"]}})
    assert rec_cold["ok"] is True
    assert rec_cold["result"]["hotSwapped"] is False


def test_bridge_fs_ops_ls_entry_types_stat_find_and_read_cap(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "fs-hardened-proj"
    ws.mkdir()
    (ws / "src").mkdir()
    (ws / "src" / "app.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (ws / "src" / "nested").mkdir()
    (ws / "src" / "nested" / "util.ts").write_text("export const u = 2;\n", encoding="utf-8")
    (ws / "regular.txt").write_text("hello\n", encoding="utf-8")
    (ws / "link.txt").symlink_to("regular.txt")
    (ws / "multi.txt").write_text(
        "".join(f"line{i}\n" for i in range(1, 11)),
        encoding="utf-8",
    )
    (ws / "sized.bin").write_bytes(b"x" * 2048)

    assert bridge.call("configure", {"cwd": str(ws), "mode": "full", "idleTimeoutSec": 60})["ok"]

    # ls returns entryTypes in one RPC
    ls_res = bridge.call("fs_op", {"op": "ls", "path": "/workspace"})
    assert ls_res["ok"] is True
    entry_types = ls_res["result"]["entryTypes"]
    assert entry_types["src"] == "dir"
    assert entry_types["regular.txt"] == "file"
    assert entry_types["link.txt"] == "symlink"

    # stat returns lightweight exists/isDirectory
    st_dir = bridge.call("fs_op", {"op": "stat", "path": "/workspace/src"})
    assert st_dir["ok"] is True
    assert st_dir["result"] == {"exists": True, "isDirectory": True}

    st_file = bridge.call("fs_op", {"op": "stat", "path": "/workspace/regular.txt"})
    assert st_file["ok"] is True
    assert st_file["result"] == {"exists": True, "isDirectory": False}

    st_missing = bridge.call("fs_op", {"op": "stat", "path": "/workspace/does-not-exist"})
    assert st_missing["ok"] is True
    assert st_missing["result"] == {"exists": False, "isDirectory": False}

    # find matches path patterns like "src/**/*.ts" and honors ignore
    find_ts = bridge.call(
        "fs_op",
        {"op": "find", "searchPath": "/workspace", "pattern": "src/**/*.ts"},
    )
    assert find_ts["ok"] is True
    assert "src/app.ts" in find_ts["result"]["results"]
    assert "src/nested/util.ts" in find_ts["result"]["results"]

    find_ignored = bridge.call(
        "fs_op",
        {
            "op": "find",
            "searchPath": "/workspace",
            "pattern": "src/**/*.ts",
            "ignore": ["**/nested/**"],
        },
    )
    assert find_ignored["ok"] is True
    assert "src/app.ts" in find_ignored["result"]["results"]
    assert "src/nested/util.ts" not in find_ignored["result"]["results"]

    # find safely neutralizes CLI flag injection patterns (e.g. "--exec=...")
    inj = bridge.call(
        "fs_op",
        {
            "op": "find",
            "searchPath": "/workspace",
            "pattern": "--exec=touch /workspace/pwned",
        },
    )
    assert inj["ok"] is True
    assert inj["result"]["results"] == []
    pwn_stat = bridge.call("fs_op", {"op": "stat", "path": "/workspace/pwned"})
    assert pwn_stat["ok"] is True
    assert pwn_stat["result"]["exists"] is False

    # read enforces maxBytes cap
    read_too_big = bridge.call(
        "fs_op",
        {"op": "read", "path": "/workspace/sized.bin", "maxBytes": 100},
    )
    assert read_too_big["ok"] is False
    assert "maxBytes" in read_too_big["error"]

    # read supports 1-indexed offset/limit line streaming
    read_slice = bridge.call(
        "fs_op",
        {"op": "read", "path": "/workspace/multi.txt", "offset": 3, "limit": 2},
    )
    assert read_slice["ok"] is True
    assert base64.b64decode(read_slice["result"]["contentB64"]) == b"line3\nline4\n"
    assert read_slice["result"]["linesRead"] == 2
    assert read_slice["result"]["truncated"] is True


def test_fs_op_stat_avoids_listdir_and_find_os_walk_fallback(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("1\n", encoding="utf-8")
    (tmp_path / "src" / "sub").mkdir()
    (tmp_path / "src" / "sub" / "b.ts").write_text("2\n", encoding="utf-8")
    (tmp_path / "src" / "ignored").mkdir()
    (tmp_path / "src" / "ignored" / "c.ts").write_text("3\n", encoding="utf-8")

    # Verify op == "stat" never invokes os.listdir or os.scandir.
    stat_harness = (
        "import os\n"
        "def _forbid(*a, **k): raise AssertionError('listdir/scandir must not be called')\n"
        "os.listdir = _forbid\n"
        "os.scandir = _forbid\n"
        + bridge_mod.REMOTE_FS_OP_PY
    )
    proc = subprocess.run(
        [sys.executable, "-c", stat_harness],
        input=json.dumps({"op": "stat", "path": str(tmp_path / "src")}).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp == {"ok": True, "data": {"exists": True, "isDirectory": True}}

    # Verify op == "find" os.walk fallback matches "src/**/*.ts", honors ignore, and resists flags.
    walk_harness = (
        "import shutil\n"
        "shutil.which = lambda _name: None\n"
        + bridge_mod.REMOTE_FS_OP_PY
    )
    proc_walk = subprocess.run(
        [sys.executable, "-c", walk_harness],
        input=json.dumps(
            {
                "op": "find",
                "searchPath": str(tmp_path),
                "pattern": "src/**/*.ts",
                "ignore": ["**/ignored/**"],
            }
        ).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    walk_resp = json.loads(proc_walk.stdout.decode("utf-8"))
    assert walk_resp["ok"] is True
    assert set(walk_resp["data"]["results"]) == {"src/a.ts", "src/sub/b.ts"}

    # Verify op == "find" rg branch honors file-level and nested-path ignore (positive glob first).
    rg_harness = (
        "import shutil\n"
        "_orig_which = shutil.which\n"
        "shutil.which = lambda name: None if name in ('fd', 'fdfind') else _orig_which(name)\n"
        + bridge_mod.REMOTE_FS_OP_PY
    )
    proc_rg = subprocess.run(
        [sys.executable, "-c", rg_harness],
        input=json.dumps(
            {
                "op": "find",
                "searchPath": str(tmp_path),
                "pattern": "**/*.ts",
                "ignore": ["b.ts", "src/ignored/*.ts"],
            }
        ).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    rg_resp = json.loads(proc_rg.stdout.decode("utf-8"))
    assert rg_resp["ok"] is True
    assert set(rg_resp["data"]["results"]) == {"src/a.ts"}


def test_exec_bash_timed_out_vs_exit_124_and_data_b64_only(
    bridge: BridgeProcess, tmp_path: Path
) -> None:
    ws = tmp_path / "timeout-proj"
    ws.mkdir()
    assert bridge.call("configure", {"cwd": str(ws), "mode": "full", "idleTimeoutSec": 60})["ok"]

    # Explicit exit 124 must report timedOut=False.
    ex124 = bridge.call("exec_bash", {"command": "exit 124", "cwd": "/workspace"})
    assert ex124["ok"] is True
    assert ex124["result"]["exitCode"] == 124
    assert ex124["result"]["timedOut"] is False

    # Actual timeout must report exitCode=124 and timedOut=True.
    to_res = bridge.call(
        "exec_bash",
        {"command": "sleep 5", "cwd": "/workspace", "timeoutSec": 0.3},
    )
    assert to_res["ok"] is True
    assert to_res["result"]["exitCode"] == 124
    assert to_res["result"]["timedOut"] is True

    # Output events emit dataB64 only (no redundant "data" field).
    req_id, q = bridge.send(
        "exec_bash",
        {"command": "echo b64-only-check", "cwd": "/workspace"},
    )
    resp = q.get(timeout=10.0)
    assert resp["ok"] is True
    assert resp["result"]["timedOut"] is False
    events = bridge.output_events.get(req_id, [])
    assert len(events) >= 1
    assert all("dataB64" in ev and "data" not in ev for ev in events)
    assert "b64-only-check" in bridge.output_text(req_id)


def test_config_bounds_running_configure_guards_stop_and_error_handling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()

    br, emitted = _make_inproc_bridge(monkeypatch, tmp_path)
    try:
        # Bounds validation matches schema/modal.schema.json
        for bad_patch in (
            {"cpu": 0},
            {"cpu": 65},
            {"memoryMb": 64},
            {"memoryMb": 400000},
            {"memoryMb": 1024.5},
            {"sandboxTimeoutSec": 30},
            {"sandboxTimeoutSec": 90000},
            {"sandboxTimeoutSec": 120.5},
            {"idleTimeoutSec": -1},
            {"idleTimeoutSec": 90000},
            {"maxArchiveMb": 0},
            {"maxArchiveMb": 4096},
            {"maxArchiveMb": 10.5},
        ):
            with pytest.raises(ValueError):
                br.handle_configure(bad_patch)

        # Boundary values accepted
        ok_cfg = br.handle_configure(
            {
                "cwd": str(ws1),
                "mode": "full",
                "cpu": 0.125,
                "memoryMb": 128,
                "sandboxTimeoutSec": 60,
                "idleTimeoutSec": 0,
                "maxArchiveMb": 2048,
            }
        )
        assert ok_cfg["cpu"] == 0.125
        assert ok_cfg["memoryMb"] == 128
        assert ok_cfg["idleTimeoutSec"] == 0.0

        # Boot sandbox with cpu=0.125, memoryMb=128
        assert br.handle_exec_bash("boot", {"command": "true", "cwd": "/workspace"})["exitCode"] == 0
        emitted.clear()

        # Changing specs via configure while running must NOT emit unapplied specs as running.
        st_after_cfg = br.handle_configure(
            {
                "cpu": 8,
                "memoryMb": 16384,
                "gpu": "H100",
                "ports": [8765],
                "volumes": {"/cache/x": "vol-x"},
            }
        )
        assert st_after_cfg["cpu"] == 0.125
        assert st_after_cfg["memoryMb"] == 128
        assert st_after_cfg["gpu"] is None
        assert st_after_cfg["ports"] == []
        assert st_after_cfg["volumes"] == {}
        assert br.handle_tunnel_list({}) == {"ports": [], "tunnels": {}}
        assert emitted == []

        # Push failure skips _pull_remote_delta cleanly.
        pull_calls: list[int] = []
        orig_push = br._push_host_delta
        orig_pull = br._pull_remote_delta
        monkeypatch.setattr(
            br,
            "_push_host_delta",
            lambda _b: (_ for _ in ()).throw(RuntimeError("push failed")),
        )
        monkeypatch.setattr(br, "_pull_remote_delta", lambda _b: (pull_calls.append(1) or (0, 0)))
        with pytest.raises(RuntimeError, match="push failed"):
            br.handle_exec_bash(
                "push-fail",
                {"command": "true", "cwd": "/workspace", "syncPush": True, "syncPull": True},
            )
        assert pull_calls == []

        # Pull failure after exec error must NOT mask the primary exec exception.
        monkeypatch.setattr(br, "_push_host_delta", orig_push)
        assert br.backend is not None
        orig_exec_stream = br.backend.exec_bash_stream
        monkeypatch.setattr(
            br.backend,
            "exec_bash_stream",
            lambda **_k: (_ for _ in ()).throw(RuntimeError("primary exec crash")),
        )
        monkeypatch.setattr(
            br,
            "_pull_remote_delta",
            lambda _b: (_ for _ in ()).throw(RuntimeError("secondary pull crash")),
        )
        with pytest.raises(RuntimeError, match="primary exec crash"):
            br.handle_exec_bash(
                "exec-crash",
                {"command": "true", "cwd": "/workspace", "syncPush": False, "syncPull": True},
            )
        monkeypatch.setattr(br.backend, "exec_bash_stream", orig_exec_stream)
        monkeypatch.setattr(br, "_pull_remote_delta", orig_pull)

        # While a command is running: configure(cwd=...) fails, stop(force=False) fails,
        # and stop(force=True) cancels active exec and stops cleanly.
        started = threading.Event()
        exec_done: dict[str, Any] = {}

        def _capture_start(ev: dict[str, Any]) -> None:
            if (
                ev.get("event") == "output"
                and ev.get("dataB64")
                and b"RUNNING" in base64.b64decode(ev["dataB64"])
            ):
                started.set()

        br.emit = _capture_start  # type: ignore[method-assign]

        def _run_slow() -> None:
            exec_done["res"] = br.handle_exec_bash(
                "slow-op",
                {"command": "echo RUNNING; sleep 20", "cwd": "/workspace"},
            )

        t = threading.Thread(target=_run_slow)
        t.start()
        assert started.wait(timeout=5.0)

        with pytest.raises(RuntimeError, match="Cannot change workspace directory"):
            br.handle_configure({"cwd": str(ws2)})

        with pytest.raises(RuntimeError, match="Cannot stop sandbox while commands are running"):
            br.handle_stop({"force": False})

        stop_res = br.handle_stop({"force": True})
        assert stop_res["state"] == "cold"
        t.join(timeout=5.0)
        assert not t.is_alive()

        # Status remains non-blocking during a slow backend.start().
        boot_entered = threading.Event()
        allow_boot = threading.Event()
        real_start = bridge_mod.LocalExecBackend.start

        def _slow_start(
            self: bridge_mod.LocalExecBackend, snapshot_image_id: str | None = None
        ) -> str:
            boot_entered.set()
            allow_boot.wait(timeout=5.0)
            return real_start(self, snapshot_image_id=snapshot_image_id)

        monkeypatch.setattr(bridge_mod.LocalExecBackend, "start", _slow_start)
        boot_thread = threading.Thread(
            target=lambda: br.handle_exec_bash("slow-boot", {"command": "true", "cwd": "/workspace"})
        )
        boot_thread.start()
        assert boot_entered.wait(timeout=5.0)

        t0 = time.monotonic()
        mid_status = br.handle_status({})
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert mid_status["state"] == "starting"

        allow_boot.set()
        boot_thread.join(timeout=10.0)
        assert not boot_thread.is_alive()
    finally:
        br.shutdown()


def test_bridge_emit_handles_broken_pipe_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    monkeypatch.setenv("PI_MODAL_BACKEND", "local-exec")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    br = bridge_mod.ModalBridge()
    try:

        class _BrokenStdout:
            def write(self, _s: str) -> int:
                raise BrokenPipeError("pipe closed")

            def flush(self) -> None:
                pass

        monkeypatch.setattr(sys, "stdout", _BrokenStdout())
        br.emit({"id": "1", "ok": True})
        assert br._shutdown.is_set()
    finally:
        br.shutdown()
