"""Local review bundles; compare touched files against the uploaded baseline."""

import difflib
import fcntl
import hashlib
import io
import json
import os
import shutil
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


def fetch_file(root, bundle, rel):
    try:
        manifest = json.loads((bundle / "review.json").read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read review manifest: {exc}") from exc
    if manifest["root"] != str(root.resolve()):
        raise ValueError("Review belongs to another workspace")
    if rel not in manifest["expected"] or is_secret_relpath(rel, manifest["sync_env"]):
        raise ValueError("File not available in review")
    validate_safe_relpath(root, rel)
    with tarfile.open(bundle / "changes.tar.gz", "r:gz") as archive:
        member = archive.getmember(rel)
        if not member.isfile():
            raise ValueError("Only regular files can be fetched")
        dest = bundle / (
            "artifact-" + hashlib.sha256(os.fsencode(rel)).hexdigest()[:16] + "-" + Path(rel).name
        )
        src = archive.extractfile(member)
        if src is None:
            raise ValueError("Missing file content")
        with src, tempfile.NamedTemporaryFile(dir=bundle) as tmp:
            shutil.copyfileobj(src, tmp)
            tmp.flush()
            os.link(tmp.name, dest)  # Publish only complete files; never overwrite.
        return dest


def pending_reviews(root, parent):
    for manifest in sorted(parent.glob("*/review.json")):
        if manifest.parent.is_symlink() or (manifest.parent / "applied").exists():
            continue
        try:
            workspace = json.loads(manifest.read_text())["root"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if workspace == str(root.resolve()):
            yield manifest.parent.name


def preview(root, bundle):
    try:
        manifest = json.loads((bundle / "review.json").read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read review manifest: {exc}") from exc
    if manifest["root"] != str(root.resolve()):
        raise RuntimeError("Review belongs to another workspace")
    entries = {}
    archive = bundle / "changes.tar.gz"
    if archive.stat().st_size:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if member.name not in manifest["expected"]:
                    continue
                stream = (
                    tar.extractfile(member) if member.isfile() and member.size <= 32768 else None
                )
                entries[member.name] = (
                    stream.read()
                    if stream
                    else (os.fsencode(member.linkname) if member.issym() else None)
                )
    for rel, expected in manifest["expected"].items():
        path = validate_safe_relpath(root, rel)
        actual = host_fingerprint(path)
        yield (
            ("CONFLICT " if actual != expected else "")
            + ("change " if rel in entries else "delete ")
            + ascii(rel)
        )
        before = b""
        if path.is_symlink():
            before = os.fsencode(os.readlink(path))
        elif path.is_file():
            before = path.read_bytes() if path.stat().st_size <= 32768 else None
        after = entries.get(rel, b"")
        if before is None or after is None or b"\0" in before or b"\0" in after:
            yield "(large or binary content omitted)"
            continue
        lines = difflib.unified_diff(
            before.decode(errors="replace").splitlines(),
            after.decode(errors="replace").splitlines(),
            fromfile="checkout",
            tofile="bundle",
            lineterm="",
        )
        for line in lines:
            yield "".join(c if c.isprintable() else ascii(c)[1:-1] for c in line)


def host_fingerprint(path):
    if path.is_symlink():
        return ["link", os.readlink(path)]
    if path.is_file():
        with path.open("rb") as stream:
            return [
                hashlib.file_digest(stream, "sha256").hexdigest(),
                bool(path.stat().st_mode & 0o100),
            ]
    return ["directory"] if path.exists() else None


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
            actual = host_fingerprint(path)
            if actual != expected:
                raise RuntimeError(f"Workspace conflict: {rel}; retained {bundle}")
        return apply_sync_back(
            root,
            (bundle / "changes.tar.gz").read_bytes(),
            manifest["deleted"],
            sync_dot_env=manifest["sync_env"],
        )
