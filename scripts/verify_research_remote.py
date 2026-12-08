#!/usr/bin/env python3
"""Stream remote log verification; explicit, sealed-only local retention.

No local copy of remote payloads is made. Default operation is read-only.
An interrupted purge leaves a private tombstone, recoverable only after
re-verifying the same remote manifest and all surviving local files.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath

if __package__:
    from . import publish_research_logs as capture
    from . import publish_research_remote as remote
else:
    import publish_research_logs as capture
    import publish_research_remote as remote

HEX = re.compile(r"[0-9a-f]{64}")
TRASH = capture.RETENTION_TRASH


def _digest(value):
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError("Invalid SHA-256")
    return value


def _generation(broker, generation):
    if broker not in capture.SOURCES:
        raise ValueError("Invalid broker")
    if generation is not None and not re.fullmatch(
        rf"{broker}-\d{{8}}T\d{{6}}Z-[0-9a-f]{{32}}", generation
    ):
        raise ValueError("Invalid generation")


def verify_remote(store, broker, generation=None):
    """Return a verified manifest, its blob SHA and pinned remote head."""
    _generation(broker, generation)
    suffix = "active/manifest.json" if generation is None else f"sealed/{generation}/manifest.json"
    manifest_path = remote.PREFIX + f"{broker}/{suffix}"
    head = store.head
    manifest_sha = store.entry(manifest_path)
    if manifest_sha is None:
        raise FileNotFoundError("Remote manifest missing")
    doc = json.loads(store.read_blob(manifest_sha))
    if (doc.get("schema") != 1 or doc.get("broker") != broker or
            doc.get("state") != ("provisional" if generation is None else "sealed") or
            (generation is not None and doc.get("generation") != generation)):
        raise ValueError("Unexpected manifest identity or state")
    if generation is not None and doc.get("omitted_unstable_files") != []:
        raise ValueError("Sealed manifest has omissions")
    chunk_size = doc["chunk_bytes"]
    if type(chunk_size) is not int or not 1 <= chunk_size <= 8 * 1024 * 1024:
        raise ValueError("Invalid chunk size")
    for relative, entry in sorted(doc["files"].items()):
        path = PurePosixPath(relative)
        if (not path.parts or path.is_absolute() or ".." in path.parts or
                path.as_posix() != relative or "\\" in relative):
            raise ValueError("Unsafe manifest path")
        size = entry["size"]
        if type(size) is not int or size < 0:
            raise ValueError("Invalid file length")
        if generation is not None and entry.get("read_state") != "stable":
            raise ValueError("Unstable sealed entry")
        chunks = entry["chunks"]
        if not isinstance(chunks, list) or len(chunks) != (size + chunk_size - 1) // chunk_size:
            raise ValueError("Invalid chunk count")
        remaining = size
        whole = hashlib.sha256()
        for value in chunks:
            digest = _digest(value)
            sha = store.entry(remote.PREFIX + f"objects/{digest[:2]}/{digest}.bin")
            if sha is None:
                raise FileNotFoundError("Remote chunk missing")
            data = store.read_blob(sha)
            if len(data) != min(remaining, chunk_size) or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Remote chunk integrity mismatch")
            whole.update(data)
            remaining -= len(data)
        if remaining or whole.hexdigest() != _digest(entry["sha256"]):
            raise ValueError("Remote file integrity mismatch")
    if store.head != head:
        raise RuntimeError("Remote verification head changed")
    return doc, manifest_sha, head


def verify_active_local(store, broker, *, root=None):
    """Deployment preflight, read-only; the caller must serialize rotation.

    Require a complete provisional readback of the current local log
    directory. This is not a seal: append-only writers can continue after
    verification and the deployment must still rotate the complete tree.
    """
    _generation(broker, None)
    root = capture.SOURCES[broker] if root is None else root
    capture._safe_directory(root)
    logs = root / "logs"
    archive = root / capture.ARCHIVE_NAME
    capture._safe_directory(logs)
    # Provision the spool before deployment so the publisher can read newly
    # rotated directories. Do not silently create it with wrong ACLs.
    capture._safe_directory(archive)
    before = logs.stat()
    if archive.stat().st_dev != before.st_dev:
        raise ValueError("Archive and logs must share a filesystem")
    doc, manifest_sha, head = verify_remote(store, broker)
    if doc.get("omitted_unstable_files") != []:
        raise ValueError("Incomplete active manifest")
    after = logs.stat()
    identity = f"{after.st_dev}:{after.st_ino}"
    if ((before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
            or doc.get("source_identity") != identity):
        raise ValueError("Active manifest belongs to a different generation")
    if not doc["files"] and any(logs.iterdir()):
        raise ValueError("Empty remote manifest for nonempty active logs")
    store._check_private()
    store.refresh()
    if store.head != head:
        raise RuntimeError("Remote main advanced; retry preflight")
    return doc, manifest_sha, head


class HashOnly:
    def put_chunk(self, data):
        return hashlib.sha256(data).hexdigest()


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_local(path, doc, *, partial=False):
    current = capture.snapshot_tree(path, HashOnly(), sealed=True)
    if current["source_identity"] != doc["source_identity"]:
        raise ValueError("Local generation identity mismatch")
    if current["chunk_bytes"] != doc["chunk_bytes"]:
        raise ValueError("Local chunk configuration mismatch")
    if partial:
        if any(doc["files"].get(name) != entry for name, entry in current["files"].items()):
            raise ValueError("Unexpected surviving local file")
    elif current["files"] != doc["files"]:
        raise ValueError("Local generation does not exactly match verified remote data")


def prune_verified(store, broker, generation, *, root=None, apply=True):
    """Explicit local deletion only after full remote and local verification.

    With apply=False, perform the same checks without modifying the spool.
    The host deployment lock prevents concurrent rotation. A private
    tombstone makes a partially interrupted rmtree safely retryable.
    """
    _generation(broker, generation)
    if generation is None:
        raise ValueError("Cannot purge active logs")
    if os.geteuid() != 0:
        raise PermissionError("Retention requires the host administrator")
    root = capture.SOURCES[broker] if root is None else root
    capture._safe_directory(root)
    doc, manifest_sha, head = verify_remote(store, broker, generation)
    lock = os.open(root.parent / ".deployment.lock", os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        archive = root / capture.ARCHIVE_NAME
        # A root-private tombstone within the spool permits atomic rename
        # while systemd grants write access ONLY to the spool mount.
        legacy = root / TRASH
        if legacy.exists() or legacy.is_symlink():
            raise ValueError("Legacy retention tombstones require manual recovery")
        trash = archive / TRASH
        source = archive / generation
        tombstone = trash / f"{generation}--{manifest_sha}"
        capture._safe_directory(archive)
        if trash.exists() or trash.is_symlink():
            capture.validate_retention_trash(trash)
        # A tombstone bound to a different manifest must never be ignored.
        if trash.exists() and any(p.name.startswith(generation + "--") and p != tombstone
                                  for p in trash.iterdir()):
            raise ValueError("Conflicting retention tombstone manifest")
        if source.exists() or source.is_symlink():
            if tombstone.exists() or tombstone.is_symlink():
                raise ValueError("Conflicting local generations")
            _check_local(source, doc)
            # No deletion if main moved during verification: retry against
            # the new immutable commit. Never rely on a stale local receipt.
            store._check_private()
            store.refresh()
            if store.head != head:
                raise RuntimeError("Remote main advanced; retry verification")
            if not apply:
                return True
            if not trash.exists():
                trash.mkdir(mode=0o700)
                _sync(archive)
            source.rename(tombstone)
            _sync(archive)
            _sync(trash)
        elif tombstone.exists() or tombstone.is_symlink():
            _check_local(tombstone, doc, partial=True)
            store._check_private()
            store.refresh()
            if store.head != head:
                raise RuntimeError("Remote main advanced; retry verification")
        else:
            return False
        if not apply:
            return True
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("Safe recursive removal unavailable")
        shutil.rmtree(tombstone)
        _sync(trash)
        return True
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--broker", required=True, choices=sorted(capture.SOURCES))
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--active", action="store_true")
    selector.add_argument("--generation")
    parser.add_argument("--require-local-active", action="store_true",
                        help="Require a complete active snapshot of the current local generation")
    parser.add_argument("--apply", action="store_true",
                        help="Explicitly purge one verified sealed generation locally")
    args = parser.parse_args()
    if args.active and args.apply:
        parser.error("Active snapshots cannot be purged")
    if args.require_local_active and not args.active:
        parser.error("--require-local-active requires --active")
    try:
        store = remote.RemoteStore(remote.GitHub(args.credential_file.read_text().strip()))
        if args.apply:
            deleted = prune_verified(store, args.broker, args.generation)
            print(f"GOBLIN_RESEARCH_RETENTION_OK removed={str(deleted).lower()}")
        else:
            if args.require_local_active:
                doc, manifest, head = verify_active_local(store, args.broker)
            else:
                doc, manifest, head = verify_remote(store, args.broker, args.generation)
            print(f"GOBLIN_RESEARCH_READBACK_OK broker={args.broker} state={doc['state']} "
                  f"files={len(doc['files'])} bytes={sum(x['size'] for x in doc['files'].values())} "
                  f"omitted={len(doc.get('omitted_unstable_files', []))} "
                  f"head={head} manifest={manifest}")
    except Exception as exc:
        print(f"GOBLIN_RESEARCH_VERIFICATION_FAILED type={type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
