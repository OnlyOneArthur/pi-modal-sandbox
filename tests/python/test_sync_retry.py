import base64
import io
import json
import subprocess
import sys
import tarfile

import bridge
import pytest


@pytest.mark.parametrize("intervening_push", [False, True])
def test_unacknowledged_pull_survives_retry(tmp_path, intervening_push):
    ws = tmp_path / "guest"
    ws.mkdir()
    params = {"workspace_dir": str(ws), "git_dir": str(tmp_path / "baseline")}

    def run(script, **extra):
        return subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps(params | extra),
            cwd=ws,
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    (ws / "removed").touch()
    run(bridge.REMOTE_INIT_SYNC_PY)
    (ws / "guest.txt").write_text("first")
    (ws / "removed").unlink()
    first = json.loads(run(bridge.REMOTE_PULL_DELTA_PY))
    assert first["changed"] == 1
    if intervening_push:
        host = tmp_path / "host.txt"
        host.write_text("from host")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(host, arcname="host.txt")
        run(bridge.REMOTE_PUSH_DELTA_PY, tar_b64=base64.b64encode(buf.getvalue()).decode())
        assert (ws / "host.txt").read_text() == "from host"
    retry = json.loads(run(bridge.REMOTE_PULL_DELTA_PY))
    assert retry["changed"] == 1
    assert retry["deleted"] == ["removed"]
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(retry["tar_b64"]))) as tar:
        guest = tar.extractfile("guest.txt")
        assert guest is not None and guest.read() == b"first"
    (ws / "guest.txt").write_text("second")
    run(bridge.REMOTE_ACK_PULL_PY, **retry["ack"])
    after = json.loads(run(bridge.REMOTE_PULL_DELTA_PY))
    assert after["changed"] == 1
    assert after["deleted"] == []
    run(bridge.REMOTE_ACK_PULL_PY, **after["ack"])
    assert json.loads(run(bridge.REMOTE_PULL_DELTA_PY))["changed"] == 0
