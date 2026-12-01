"""Opt-in Modal cloud sandbox worker for Pi (pi-subagents external-cli runner)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pi_modal_core import (
    DEFAULT_MAX_ARCHIVE_MB,
    EXCLUDED_WALK_DIRS,
    STDIN_CHUNK_BYTES,
    VERSION,
    ImageSpec,
    build_modal_image,
    build_workspace_tar_gz,
    detect_pi_version,
    format_doctor_text,
    has_modal_auth,
    is_unsafe_sync_root,
    load_global_modal_config,
    load_project_modal_config_with_warnings,
    normalize_volume_map,
    resolve_pi_agent_dir,
    resolve_pi_cloud_config,
    resolve_volumes,
    run_doctor_checks,
    to_bytes,
    validate_config_bounds,
)
from review import apply_bundle, fetch_file, pending_reviews, preview, save_bundle


def log(msg: str) -> None:
    sys.stderr.write(f"[pi-modal-worker] {msg}\n")
    sys.stderr.flush()


def _build_worker_exclude_content() -> str:
    lines = [".git/"] + [f"{d}/" for d in sorted(EXCLUDED_WALK_DIRS - {".git"})]
    return "\n".join(lines) + "\n"


def resolve_worker_runtime_config(
    cwd: Path,
    agent_dir: Path,
    trusted_project: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Merge defaults -> global modal-backend.json -> project .pi/modal.json -> env overrides."""
    env_map = os.environ if env is None else env
    global_cfg = load_global_modal_config(agent_dir)
    project_cfg, trust_warnings = load_project_modal_config_with_warnings(
        cwd,
        trusted_project=trusted_project,
        global_cfg=global_cfg,
        env=env_map,
    )
    for warn in trust_warnings:
        log(f"warning: {warn}")

    merged: dict[str, Any] = {
        "cpu": 4.0,
        "memoryMb": 8192,
        "gpu": None,
        "sandboxTimeoutSec": 1800,
        "maxArchiveMb": DEFAULT_MAX_ARCHIVE_MB,
        "syncDotEnv": False,
        "allowHomeDirSync": False,
        "image": {},
        "volumes": {},
    }
    for key in (
        "cpu",
        "memoryMb",
        "gpu",
        "sandboxTimeoutSec",
        "maxArchiveMb",
        "syncDotEnv",
        "allowHomeDirSync",
        "image",
        "volumes",
    ):
        if key in global_cfg:
            merged[key] = global_cfg[key]

    # Project scope can override privileged keys only when project is explicitly trusted.
    for key in ("cpu", "memoryMb", "gpu", "sandboxTimeoutSec", "maxArchiveMb", "image", "volumes"):
        if key in project_cfg:
            merged[key] = project_cfg[key]

    if env_map.get("PI_MODAL_CPU"):
        merged["cpu"] = env_map["PI_MODAL_CPU"]
    if env_map.get("PI_MODAL_MEMORY_MB"):
        merged["memoryMb"] = env_map["PI_MODAL_MEMORY_MB"]
    if "PI_MODAL_GPU" in env_map:
        raw_gpu = env_map["PI_MODAL_GPU"].strip()
        merged["gpu"] = None if (not raw_gpu or raw_gpu.lower() in {"off", "none"}) else raw_gpu
    if env_map.get("PI_MODAL_TIMEOUT_SEC"):
        merged["sandboxTimeoutSec"] = env_map["PI_MODAL_TIMEOUT_SEC"]
    if env_map.get("PI_MODAL_MAX_ARCHIVE_MB"):
        merged["maxArchiveMb"] = env_map["PI_MODAL_MAX_ARCHIVE_MB"]

    merged.update(validate_config_bounds(merged))
    merged["volumes"] = normalize_volume_map(merged.get("volumes"))
    return merged


class ModalSandboxRunner:
    def __init__(self, pi_version: str, runtime_cfg: dict[str, Any]) -> None:
        if not has_modal_auth():
            raise RuntimeError("Modal is not authenticated yet. Run: modal setup")
        import modal

        self.workspace_dir = "/workspace"
        self.tmp_dir = "/tmp"
        app_name = os.environ.get("PI_MODAL_APP", "pi-modal-worker")
        cpu = float(runtime_cfg["cpu"])
        memory = int(runtime_cfg["memoryMb"])
        timeout = int(runtime_cfg["sandboxTimeoutSec"])
        gpu = runtime_cfg.get("gpu") or None
        spec = ImageSpec.from_dict(runtime_cfg.get("image"), pi_version=pi_version)
        volumes = resolve_volumes(modal, runtime_cfg.get("volumes"))

        log(
            f"creating Modal sandbox (app={app_name}, cpu={cpu}, memory={memory}MiB,"
            f" gpu={gpu or 'none'}, pi={spec.pi_version})"
        )
        app = modal.App.lookup(app_name, create_if_missing=True)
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
        if volumes:
            create_kwargs["volumes"] = volumes
        self.sb = modal.Sandbox.create(**create_kwargs)
        self._closed = False

    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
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

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self.sb.terminate()
            except Exception as exc:  # noqa: BLE001 — best-effort Modal cleanup
                log(f"warning: sandbox terminate failed: {exc}")


class LocalExecRunner:
    """Isolated local subprocess backend for offline E2E verification."""

    def __init__(self, runtime_cfg: dict[str, Any]) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="pi-modal-local-")
        self._root = Path(self._tempdir.name)
        self.workspace_dir = str(self._root / "workspace")
        self.tmp_dir = str(self._root / "tmp")
        self.home_dir = str(self._root / "home")
        self.runtime_cfg = runtime_cfg
        try:
            for directory in (self.workspace_dir, self.tmp_dir, self.home_dir):
                Path(directory).mkdir()
        except OSError:
            self._tempdir.cleanup()
            raise
        self._closed = False

    def run_exec(
        self,
        argv: list[str],
        stdin_bytes: bytes | None = None,
        workdir: str | None = None,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        env = os.environ.copy()
        env["HOME"] = self.home_dir
        env["TMPDIR"] = self.tmp_dir
        image_cfg = self.runtime_cfg.get("image")
        if isinstance(image_cfg, dict) and isinstance(image_cfg.get("env"), dict):
            for k, v in image_cfg["env"].items():
                env[str(k)] = str(v)
        proc = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            cwd=workdir,
            env=env,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._tempdir.cleanup()


def upload_bytes(runner: Any, remote_path: str, data: bytes, mode: str | None = None) -> None:
    b64 = base64.b64encode(data)
    chmod_cmd = f' && chmod {mode} "$1"' if mode else ""
    rc, _, err = runner.run_exec(
        [
            "sh",
            "-c",
            f'mkdir -p "$(dirname "$1")" && base64 -d > "$1"{chmod_cmd}',
            "_",
            remote_path,
        ],
        stdin_bytes=b64,
    )
    if rc != 0:
        raise RuntimeError(
            f"Upload failed for {remote_path} (exit {rc}): {err.decode('utf-8', errors='replace').strip()}"
        )


def download_bytes(runner: Any, remote_path: str) -> bytes:
    rc, out, err = runner.run_exec(
        ["sh", "-c", 'if [ -f "$1" ]; then base64 "$1"; fi', "_", remote_path],
    )
    if rc != 0:
        raise RuntimeError(
            f"Download failed for {remote_path} (exit {rc}): {err.decode('utf-8', errors='replace').strip()}"
        )
    stripped = out.strip()
    return base64.b64decode(stripped) if stripped else b""


def run_doctor(as_json: bool, allow_unauthed: bool) -> int:
    report = run_doctor_checks(cwd=Path.cwd(), require_cloud_provider=True)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_doctor_text(report, "pi-modal-worker"))
    if report["ok"]:
        return 0
    if allow_unauthed and report["modalSdk"]["ok"]:
        return 0
    return 1


def run_worker() -> int:
    prompt = sys.stdin.read()
    if not prompt.strip():
        log("error: empty prompt on stdin")
        return 1

    cwd = Path.cwd()
    agent_dir = resolve_pi_agent_dir()
    pi_version = detect_pi_version(agent_dir)
    runtime_cfg = resolve_worker_runtime_config(cwd=cwd, agent_dir=agent_dir)

    sync_enabled = os.environ.get("PI_MODAL_SYNC", "1") != "0"
    sync_on_error = os.environ.get("PI_MODAL_SYNC_ON_ERROR", "0") == "1"
    backend = os.environ.get("PI_MODAL_BACKEND", "modal").strip().lower()
    timeout_sec = int(runtime_cfg["sandboxTimeoutSec"])
    max_mb = int(runtime_cfg["maxArchiveMb"])
    sync_dot_env = bool(runtime_cfg["syncDotEnv"])
    allow_home = bool(runtime_cfg["allowHomeDirSync"])

    if is_unsafe_sync_root(cwd, allow_home):
        raise RuntimeError(
            f"Refusing to pack or sync home/root directory ({cwd.resolve()}) with Modal worker. "
            "Run inside a project directory."
        )

    cfg = resolve_pi_cloud_config(cwd=cwd, agent_dir=agent_dir)
    if cfg.get("warning"):
        log(f"warning: {cfg['warning']}")
    workspace_tar, file_count = build_workspace_tar_gz(
        cwd, max_mb=max_mb, sync_dot_env=sync_dot_env
    )
    log(
        f"packed {file_count} files ({len(workspace_tar) / 1024:.1f} KiB) from {cwd};"
        f" provider={cfg['provider']} model={cfg['model']} backend={backend}"
    )

    if backend == "modal":
        runner: Any = ModalSandboxRunner(pi_version=pi_version, runtime_cfg=runtime_cfg)
    elif backend == "local-exec":
        runner = LocalExecRunner(runtime_cfg=runtime_cfg)
    else:
        raise RuntimeError(
            f"Unsupported PI_MODAL_BACKEND={backend!r}; expected 'modal' or 'local-exec'."
        )

    def _handle_signal(signum: int, _frame: Any) -> None:
        log(f"received signal {signum}; terminating sandbox")
        runner.close()
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        ws_dir = runner.workspace_dir
        tmp_dir = runner.tmp_dir
        pi_agent_remote = f"{tmp_dir}/pi-agent"
        sync_git_dir = f"{tmp_dir}/pi-sync-git"

        if workspace_tar:
            upload_bytes(runner, f"{tmp_dir}/workspace.tar.gz", workspace_tar)
        upload_bytes(runner, f"{tmp_dir}/prompt.txt", prompt.encode("utf-8"))
        upload_bytes(
            runner,
            f"{pi_agent_remote}/settings.json",
            json.dumps(cfg["remote_settings"], indent=2).encode("utf-8"),
        )
        if cfg["remote_models"]:
            upload_bytes(
                runner,
                f"{pi_agent_remote}/models.json",
                json.dumps(cfg["remote_models"], indent=2).encode("utf-8"),
            )
        upload_bytes(
            runner,
            f"{pi_agent_remote}/auth.json",
            json.dumps(cfg["remote_auth"], indent=2).encode("utf-8"),
            mode="600",
        )

        # Unpack workspace and record pre-run baseline commit in an out-of-tree git dir.
        unpack_part = (
            f"tar -xzf {shlex.quote(f'{tmp_dir}/workspace.tar.gz')} && " if workspace_tar else ""
        )
        exclude_content = _build_worker_exclude_content()
        exclude_file = f"{sync_git_dir}/info/exclude"
        prep_script = (
            f"chmod 700 {shlex.quote(pi_agent_remote)} && "
            f"mkdir -p {shlex.quote(ws_dir)} && cd {shlex.quote(ws_dir)} && "
            f"{unpack_part}"
            f"GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)} git init -q && "
            f"mkdir -p {shlex.quote(f'{sync_git_dir}/info')} && "
            f"printf '%s' {shlex.quote(exclude_content)} > {shlex.quote(exclude_file)} && "
            f'GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)} git config user.email "modal-worker@pi.local" && '
            f'GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)} git config user.name "pi-modal-worker" && '
            f"GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)} git add -A && "
            f'GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)} git commit -q --allow-empty -m "pi-modal-baseline"'
        )
        rc, _, err = runner.run_exec(["sh", "-c", prep_script])
        if rc != 0:
            raise RuntimeError(
                f"Sandbox workspace prep failed (exit {rc}): {err.decode('utf-8', errors='replace').strip()}"
            )

        pi_cmd = os.environ.get("PI_MODAL_PI_CMD", "pi") if backend == "local-exec" else "pi"
        pi_argv = [
            pi_cmd,
            "--print",
            "--no-session",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--approve",
            "--agent-dir",
            pi_agent_remote,
            "--provider",
            cfg["provider"],
            "--model",
            cfg["model"],
        ]
        run_cmd = (
            f"cd {shlex.quote(ws_dir)} && "
            f"{shlex.join(pi_argv)} < {shlex.quote(f'{tmp_dir}/prompt.txt')}"
        )
        pi_rc, pi_out, pi_err = runner.run_exec(["sh", "-c", run_cmd], timeout=timeout_sec)

        if pi_err:
            sys.stderr.write(pi_err.decode("utf-8", errors="replace"))
            if not pi_err.endswith(b"\n"):
                sys.stderr.write("\n")
            sys.stderr.flush()

        if sync_enabled and (pi_rc == 0 or sync_on_error):
            max_bytes = max_mb * 1024 * 1024
            git_env = f"GIT_DIR={shlex.quote(sync_git_dir)} GIT_WORK_TREE={shlex.quote(ws_dir)}"
            changed_bin = shlex.quote(f"{tmp_dir}/changed.bin")
            deleted_bin = shlex.quote(f"{tmp_dir}/deleted.bin")
            changes_tar_path = shlex.quote(f"{tmp_dir}/changes.tar.gz")
            export_script = (
                f"cd {shlex.quote(ws_dir)} && "
                f"{git_env} git add -A && "
                f"{git_env} git diff --no-renames --cached --name-only --diff-filter=ACMRTUXB -z HEAD > {changed_bin} && "
                f"{git_env} git diff --no-renames --cached --name-only --diff-filter=D -z HEAD > {deleted_bin} && "
                f"if [ -s {changed_bin} ]; then "
                f"tar --null -T {changed_bin} -czf {changes_tar_path} && "
                f"size=$(wc -c < {changes_tar_path} | tr -d '[:space:]') && "
                f'if [ "$size" -gt {max_bytes} ]; then '
                f'echo "Workspace export archive is ${{size}} bytes, exceeding maxArchiveMb={max_mb} ({max_bytes} bytes)." >&2; '
                f"rm -f {changes_tar_path}; "
                "exit 27; "
                "fi; "
                "fi"
            )
            exp_rc, _, exp_err = runner.run_exec(["sh", "-c", export_script])
            if exp_rc != 0:
                raise RuntimeError(
                    f"Workspace diff export failed (exit {exp_rc}): {exp_err.decode('utf-8', errors='replace').strip()}"
                )
            changes_tar = download_bytes(runner, f"{tmp_dir}/changes.tar.gz")
            if len(changes_tar) > max_bytes:
                raise RuntimeError(
                    f"Workspace export archive is {len(changes_tar) / (1024 * 1024):.1f} MiB,"
                    f" exceeding maxArchiveMb={max_mb}."
                )
            deleted_nul = download_bytes(runner, f"{tmp_dir}/deleted.bin")
            if changes_tar or deleted_nul:
                bundle = save_bundle(
                    agent_dir, cwd, workspace_tar, changes_tar, deleted_nul, sync_dot_env
                )
                log(f"review bundle: {bundle}")
                if os.environ.get("PI_MODAL_SYNC") != "review":
                    apply_bundle(cwd, bundle)
                    shutil.rmtree(bundle)

        if pi_out:
            sys.stdout.buffer.write(pi_out)
            sys.stdout.buffer.flush()
        return pi_rc
    finally:
        runner.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pi-modal-worker",
        description="Run headless Pi inside an isolated Modal cloud sandbox and sync workspace edits back.",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Check Modal SDK, auth, and Pi cloud provider config.",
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
    parser.add_argument(
        "--apply", metavar="REVIEW_ID", help="Apply a saved review in its original workspace."
    )
    parser.add_argument("--reviews", action="store_true", help="List pending local reviews")
    parser.add_argument("--diff", metavar="REVIEW_ID", help="Preview a saved review")
    parser.add_argument(
        "--fetch",
        nargs=2,
        metavar=("REVIEW_ID", "PATH"),
        help="Copy one regular file from a review",
    )
    args = parser.parse_args(argv)

    if args.version:
        print(f"pi-modal-worker {VERSION}")
        return 0

    try:
        if args.reviews:
            for name in pending_reviews(Path.cwd(), resolve_pi_agent_dir() / "modal-reviews"):
                print(name)
            return 0
        if args.apply or args.diff or args.fetch:
            name = args.apply or args.diff or args.fetch[0]
            if not name.replace("_", "").isalnum():
                raise ValueError("Invalid review ID")
            bundle = resolve_pi_agent_dir() / "modal-reviews" / name
            if bundle.is_symlink():
                raise ValueError("Invalid review directory")
            if args.fetch:
                print(fetch_file(Path.cwd(), bundle, args.fetch[1]))
            elif args.diff:
                for line in preview(Path.cwd(), bundle):
                    print(line)
            else:
                apply_bundle(Path.cwd(), bundle)
                (bundle / "applied").touch()
                print("Applied " + name)
            return 0
        if args.doctor:
            return run_doctor(as_json=args.as_json, allow_unauthed=args.allow_unauthed)
        return run_worker()
    except Exception as exc:  # noqa: BLE001 — top-level CLI error boundary
        log(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
