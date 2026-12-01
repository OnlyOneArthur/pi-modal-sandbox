import os
import subprocess
import sys
from pathlib import Path

from pi_modal_core import build_workspace_tar_gz
from review import save_bundle


def test_offline_review(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    agent = tmp_path / "agent"
    f = root / "shared"
    f.write_text("base\n")
    baseline = build_workspace_tar_gz(root)[0]
    f.write_text("worker\n")
    bundle = save_bundle(agent, root, baseline, build_workspace_tar_gz(root)[0], [], False)

    def run(*args):
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[2] / "python/worker.py"), *args],
            cwd=root,
            env={**os.environ, "PI_CODING_AGENT_DIR": str(agent)},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    assert bundle.name in run("--reviews").stdout
    fetched = run("--fetch", bundle.name, "shared")
    assert fetched.returncode == 0, fetched.stderr
    artifact = Path(fetched.stdout.strip())
    assert artifact.read_text() == "worker\n" and not artifact.is_relative_to(root)
    artifact.write_text("keep")
    assert run("--fetch", bundle.name, "shared").returncode != 0
    assert artifact.read_text() == "keep" and bundle.name in run("--reviews").stdout
    assert run("--fetch", bundle.name, "missing").returncode != 0
    f.write_text("host\n")
    diff = run("--diff", bundle.name)
    assert diff.returncode == 0 and all(s in diff.stdout for s in ("CONFLICT", "-host", "+worker"))
    assert run("--apply", bundle.name).returncode != 0 and f.read_text() == "host\n"
    f.write_text("base\n")
    assert run("--apply", bundle.name).returncode == 0 and f.read_text() == "worker\n"
    assert bundle.name not in run("--reviews").stdout
