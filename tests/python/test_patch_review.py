import pytest
from pi_modal_core import build_workspace_tar_gz
from review import apply_bundle, save_bundle


def test_two_workers_cannot_overwrite_each_other(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    f = root / "shared"
    f.write_text("base")
    baseline = build_workspace_tar_gz(root)[0]
    bundles = []
    for value in ["worker1", "worker2"]:
        f.write_text(value)
        bundles.append(
            save_bundle(tmp_path, root, baseline, build_workspace_tar_gz(root)[0], [], False)
        )
    f.write_text("base")
    apply_bundle(root, bundles[0])
    with pytest.raises(RuntimeError, match="conflict"):
        apply_bundle(root, bundles[1])
    assert f.read_text() == "worker1"
