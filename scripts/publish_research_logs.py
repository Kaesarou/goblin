#!/usr/bin/env python3
"""Host-only publisher for DEMO research logs. No broker or runtime dependencies.

Run with a dedicated clone of the private goblin-logs repository. Finalized
generations are immutable; live manifests are provisional, never golden data.
The publisher never deletes source files and never uses force-push.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

SOURCES = {
    "etoro_demo": Path("/opt/goblin/data"),
    "alpaca_demo": Path("/opt/goblin-alpaca/data"),
}
ARCHIVE_NAME = ".research-archive"
NAMESPACE = Path("research/v1")
CHUNK_BYTES = 8 * 1024 * 1024
REMOTE_URLS = {
    "git@github.com:Kaesarou/goblin-logs.git",
    "ssh://git@github.com/Kaesarou/goblin-logs.git",
    "https://github.com/Kaesarou/goblin-logs.git",
}


class SnapshotChanged(RuntimeError):
    """The live tree changed in a way that cannot be safely captured."""


def _safe_directory(path: Path) -> None:
    if path.resolve() != path.absolute() or not path.is_dir():
        raise ValueError("Unsafe or missing directory")


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _safe_directory(path.parent)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Unsafe publication target")
    fd, temporary = tempfile.mkstemp(prefix=".goblin-publish-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _put_chunk(store: Path, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    target = store / "objects" / digest[:2] / (digest + ".bin")
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_file() or target.resolve() != target.absolute():
            raise ValueError("Unsafe content-addressed object")
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError("Corrupt content-addressed object")
    else:
        _atomic_write(target, data)
    return digest


def _read_file(path: Path, store: Path, sealed: bool) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("Refusing link or non-regular log entry")
        remaining = before.st_size
        chunks = []
        whole = hashlib.sha256()
        while remaining:
            block = handle.read(min(CHUNK_BYTES, remaining))
            if not block:
                raise SnapshotChanged("File truncated during read")
            whole.update(block)
            chunks.append(_put_chunk(store, block))
            remaining -= len(block)
        after = os.fstat(handle.fileno())
        current = path.lstat()
        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
            raise SnapshotChanged("File replaced during read")
        if (after.st_dev, after.st_ino, after.st_nlink) != (before.st_dev, before.st_ino, 1):
            raise SnapshotChanged("File identity changed")
        unchanged = (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        )
        # Known append-only streams can provide an initial-size prefix. It may
        # end inside a record/gzip member. The research reader must explicitly
        # discard incomplete tails and cannot treat these as sealed evidence.
        append_prefix = (
            not sealed
            and path.name.endswith((".jsonl", ".jsonl.gz", ".log"))
            and after.st_size > before.st_size
        )
        if not unchanged and not append_prefix:
            raise SnapshotChanged("Non-append file changed during read")
        return {
            "size": before.st_size,
            "sha256": whole.hexdigest(),
            "chunks": chunks,
            "read_state": "stable" if unchanged else "append_prefix",
        }


def snapshot_tree(source: Path, store: Path, *, sealed: bool) -> dict:
    _safe_directory(source)
    root_stat = source.stat()
    # Reject nested mounts as well as symlinks, including same-device bind mounts.
    with Path("/proc/self/mountinfo").open(encoding="utf-8", errors="surrogateescape") as handle:
        for line in handle:
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4]))
            if mount.is_relative_to(source):
                raise ValueError("Refusing mounted log tree")
    files = {}
    omitted = []

    def fail(error: OSError) -> None:
        raise error

    for directory, subdirs, names in os.walk(source, followlinks=False, onerror=fail):
        directory = Path(directory)
        for subdir in subdirs:
            _safe_directory(directory / subdir)
        for name in sorted(names):
            path = directory / name
            relative = path.relative_to(source).as_posix()
            try:
                files[relative] = _read_file(path, store, sealed)
            except (FileNotFoundError, SnapshotChanged):
                if sealed:
                    raise
                omitted.append(relative)
    current = source.stat()
    if (root_stat.st_dev, root_stat.st_ino) != (current.st_dev, current.st_ino):
        raise SnapshotChanged("Log root rotated during scan")
    return {
        "schema": 1,
        "state": "sealed" if sealed else "provisional",
        "source_identity": f"{root_stat.st_dev}:{root_stat.st_ino}",
        "chunk_bytes": CHUNK_BYTES,
        "files": files,
        "omitted_unstable_files": sorted(omitted),
    }


def _manifest(path: Path, document: dict) -> None:
    payload = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
    if path.exists() and not path.is_symlink() and path.read_bytes() == payload:
        return
    _atomic_write(path, payload)


def collect(store: Path, sources: dict[str, Path] = SOURCES) -> None:
    for broker, root in sources.items():
        if broker not in SOURCES:
            raise ValueError("Unsupported broker")
        if not root.exists():
            continue
        _safe_directory(root)
        archive = root / ARCHIVE_NAME
        if archive.exists() or archive.is_symlink():
            _safe_directory(archive)
            for generation in sorted(archive.iterdir()):
                if not re.fullmatch(rf"{broker}-\d{{8}}T\d{{6}}Z-[0-9a-f]{{32}}", generation.name):
                    raise ValueError("Unexpected sealed generation")
                _safe_directory(generation)
                target = store / broker / "sealed" / generation.name / "manifest.json"
                if target.exists():
                    if target.is_symlink() or target.resolve() != target.absolute():
                        raise ValueError("Unsafe sealed manifest")
                    # Created last, after all objects. Never overwrite.
                    continue
                doc = snapshot_tree(generation, store, sealed=True)
                _manifest(target, {**doc, "broker": broker, "generation": generation.name})
        logs = root / "logs"
        target = store / broker / "active" / "manifest.json"
        if logs.exists() or logs.is_symlink():
            try:
                doc = snapshot_tree(logs, store, sealed=False)
            except (FileNotFoundError, SnapshotChanged):
                # The deployment rotated this generation during the scan.
                # A subsequent cycle will pick up its sealed counterpart.
                continue
        else:
            doc = {"schema": 1, "state": "absent", "files": {}}
        _manifest(target, {**doc, "broker": broker})


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    ).stdout


def _check_worktree(repo: Path) -> None:
    for args in (
        ("diff", "--name-only", "-z"),
        ("diff", "--cached", "--name-only", "-z"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ):
        for name in _git(repo, *args).split(b"\0"):
            if name and not name.startswith(b"research/v1/"):
                raise ValueError("Unrelated changes in publisher clone")


def publish(repo: Path) -> None:
    repo = repo.absolute()
    _safe_directory(repo)
    _safe_directory(repo / ".git")
    for args in (("remote", "get-url", "--all", "origin"),
                 ("remote", "get-url", "--push", "--all", "origin")):
        urls = _git(repo, *args).decode().splitlines()
        if len(urls) != 1 or urls[0] not in REMOTE_URLS:
            raise ValueError("Refusing unexpected Git repository or push destination")
    if _git(repo, "branch", "--show-current").decode().strip() != "main":
        raise ValueError("Publisher requires main")
    lock = os.open(repo / ".git" / "goblin-publisher.lock",
                   os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _check_worktree(repo)
        # Reconcile a normal fast-forward only; a competing writer or
        # divergent history must never trigger reset, rebase or force-push.
        _git(repo, "fetch", "origin", "main")
        _git(repo, "merge", "--ff-only", "origin/main")
        collect(repo / NAMESPACE)
        _check_worktree(repo)
        if (repo / NAMESPACE).exists():
            _git(repo, "add", "--", str(NAMESPACE))
        if _git(repo, "diff", "--cached", "--name-only", "-z"):
            _git(repo, "commit", "-m", "Publish DEMO research log snapshots")
        _git(repo, "push", "origin", "HEAD:refs/heads/main")
        # No local deletion until a separate, independently verified
        # remote-retention protocol is implemented and activated.
        print("GOBLIN_RESEARCH_LOG_PUBLICATION_OK", flush=True)
    finally:
        os.close(lock)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    args = parser.parse_args()
    try:
        publish(args.repo)
    except Exception as exc:
        # Never print raw broker content, Git output, URLs or environment.
        print(f"GOBLIN_RESEARCH_LOG_PUBLICATION_FAILED type={type(exc).__name__}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
