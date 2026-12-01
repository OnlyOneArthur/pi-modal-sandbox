import tarfile

import pytest
from bridge import LocalExecBackend


def test_snapshot_rejection_preserves_archive(tmp_path):
    snapshot = tmp_path / "snapshot.tar.gz"
    with tarfile.open(snapshot, "w:gz") as archive:
        pipe = tarfile.TarInfo("unused-pipe")
        pipe.type = tarfile.FIFOTYPE
        archive.addfile(pipe)
    original = snapshot.read_bytes()
    backend = LocalExecBackend({}, tmp_path)
    try:
        with pytest.raises(tarfile.SpecialFileError, match="unused-pipe"):
            backend.start(f"snap:{snapshot}")
        assert snapshot.read_bytes() == original
    finally:
        backend.terminate()
