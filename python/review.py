"""Local review bundles; compare touched files against the uploaded baseline."""

import fcntl
import hashlib
import io
import json
import os
import tarfile
import tempfile
from pathlib import Path

from pi_modal_core import apply_sync_back, is_secret_relpath, validate_safe_relpath


def fingerprint(data, mode):
    return [hashlib.sha256(data).hexdigest(), bool(mode & 0o100)]


def archive_entries(raw):
    if raw:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for m in tar:
                if m.isfile():
                    stream = tar.extractfile(m)
                    if stream is None:
                        raise ValueError(f"Missing entry: {m.name}")
                    yield m.name, fingerprint(stream.read(), m.mode)
                elif m.issym():
                    yield m.name, ["link", m.linkname]


def save_bundle(agent, root, baseline, changes, deleted, sync_env):
    parent = agent / "modal-reviews"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    bundle = Path(tempfile.mkdtemp(dir=parent))
    if isinstance(deleted, bytes):
        deleted = [os.fsdecode(p) for p in deleted.split(b"\0") if p]
    names = {p for p, _ in archive_entries(changes)} | set(deleted)
    base = dict(archive_entries(baseline))
    expected = {p: base.get(p) for p in sorted(names) if not is_secret_relpath(p, sync_env)}
    (bundle / "changes.tar.gz").write_bytes(changes)
    (bundle / "review.json").write_text(
        json.dumps(
            {
                "root": str(root.resolve()),
                "expected": expected,
                "deleted": deleted,
                "sync_env": sync_env,
            },
            indent=2,
        )
    )
    return bundle


def apply_bundle(root, bundle):
    try:
        manifest = json.loads((bundle / "review.json").read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read review manifest in {bundle}: {exc}") from exc
    if manifest["root"] != str(root.resolve()):
        raise RuntimeError("Review belongs to another workspace")
    with (bundle.parent / ".apply.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for rel, expected in manifest["expected"].items():
            path = validate_safe_relpath(root, rel)
            actual = None
            if path.is_symlink():
                actual = ["link", os.readlink(path)]
            elif path.is_file():
                actual = fingerprint(path.read_bytes(), path.stat().st_mode)
            elif path.exists():
                actual = ["directory"]
            if actual != expected:
                raise RuntimeError(f"Workspace conflict: {rel}; retained {bundle}")
        return apply_sync_back(
            root,
            (bundle / "changes.tar.gz").read_bytes(),
            manifest["deleted"],
            sync_dot_env=manifest["sync_env"],
        )
