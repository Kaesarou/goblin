#!/usr/bin/env python3
"""Bounded host maintenance of sealed DEMO archives. Never acts on active logs."""
from __future__ import annotations

import argparse
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import publish_research_logs as capture
    from . import publish_research_remote as remote
    from . import verify_research_remote as verifier
else:
    import publish_research_logs as capture
    import publish_research_remote as remote
    import verify_research_remote as verifier

MIN_FREE = 5 * 1024**3
WARN_PERCENT = 70
BLOCK_PERCENT = 85
MAX_PER_BROKER = 1
TARGET_AGE_HOURS = 24
ACTIVATION = Path("/etc/goblin-log-publisher/enable-verified-retention")
ACTIVATION_CONTENT = b"GOBLIN_ENABLE_VERIFIED_RETENTION_V1\n"


def automatic_apply(path=ACTIVATION):
    """No scheduled deletion without an explicit root-owned activation file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or handle.read(128) != ACTIVATION_CONTENT):
            raise ValueError("Invalid automatic retention activation file")
    return True


def disk_status(path):
    usage = os.statvfs(path)
    used = usage.f_blocks - usage.f_bfree
    available = usage.f_bavail
    denominator = used + available
    if denominator <= 0 or available < 0:
        raise ValueError("Invalid filesystem statistics")
    percent = (100 * used + denominator - 1) // denominator
    free = available * usage.f_frsize
    state = ("BLOCK" if free < MIN_FREE or percent >= BLOCK_PERCENT
             else "WARN" if percent >= WARN_PERCENT else "OK")
    return state, percent, free


def report_disk(paths):
    blocked = False
    for path in paths:
        state, percent, free = disk_status(path)
        print(f"GOBLIN_RESEARCH_DISK_{state} path={path} usage_pct={percent} free_bytes={free}",
              flush=True)
        blocked |= state == "BLOCK"
    return blocked


def candidates(root, broker):
    """Enumerate broker-specific sealed generations and interrupted removals."""
    capture._safe_directory(root)
    result = set()
    archive = root / capture.ARCHIVE_NAME
    legacy = root / verifier.TRASH
    if legacy.exists() or legacy.is_symlink():
        raise ValueError("Legacy retention tombstones require manual recovery")
    trash = archive / verifier.TRASH
    if trash.exists() or trash.is_symlink():
        capture.validate_retention_trash(trash)
    for directory, tombstones in ((archive, False), (trash, True)):
        if not directory.exists() and not directory.is_symlink():
            continue
        capture._safe_directory(directory)
        for path in directory.iterdir():
            if not tombstones and path == trash:
                continue
            capture._safe_directory(path)
            name = path.name
            if tombstones:
                name, separator, digest = name.partition("--")
                if not separator or not re.fullmatch(r"[0-9a-f]{40}", digest):
                    raise ValueError("Unexpected retention tombstone")
            verifier._generation(broker, name)
            result.add(name)
    return sorted(result)


def maintain(store_factory, sources, *, apply=False, now=None):
    """At most one oldest generation per broker per invocation.

    A fresh pinned remote store is mandatory for each attempt. A failed
    readback, local mismatch, held deployment lock or exhausted request budget
    leaves that generation untouched. Report failures rather than hiding them.
    """
    now = datetime.now(timezone.utc) if now is None else now
    failed = False
    for broker, root in sources.items():
        try:
            if not root.exists() and not root.is_symlink():
                continue
            names = candidates(root, broker)
        except Exception as exc:
            print(f"GOBLIN_RESEARCH_RETENTION_FAILED broker={broker} type={type(exc).__name__}", flush=True)
            failed = True
            continue
        for generation in names:
            stamp = generation.split("-")[1]
            created = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            if (now - created).total_seconds() >= TARGET_AGE_HOURS * 3600:
                print(f"GOBLIN_RESEARCH_RETENTION_BACKLOG broker={broker} generation={generation}", flush=True)
        for generation in names[:MAX_PER_BROKER]:
            try:
                checked = verifier.prune_verified(store_factory(), broker, generation,
                                                   root=root, apply=apply)
                if not checked:
                    raise RuntimeError("Generation disappeared before retention check")
                state = "REMOVED" if apply else "VERIFIED"
                print(f"GOBLIN_RESEARCH_RETENTION_{state} broker={broker} generation={generation}", flush=True)
            except Exception as exc:
                print(f"GOBLIN_RESEARCH_RETENTION_FAILED broker={broker} generation={generation} "
                      f"type={type(exc).__name__}", flush=True)
                failed = True
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--check-disk", action="store_true", help="Only report disk pressure")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Explicitly allow verified sealed retention")
    mode.add_argument("--automatic", action="store_true", help="Apply only with root-owned activation file")
    args = parser.parse_args()
    if args.check_disk and (args.apply or args.automatic):
        parser.error("--check-disk cannot delete anything")
    if not args.check_disk and args.credential_file is None:
        parser.error("--credential-file is required for verification")
    try:
        # Root filesystem also contains the Docker storage on the current VPS.
        paths = [Path("/"), *(root for root in capture.SOURCES.values() if root.exists())]
        blocked = report_disk(paths)
        if args.check_disk:
            return 75 if blocked else 0
        if os.geteuid() != 0:
            raise PermissionError("Retention requires the host administrator")
        apply = args.apply or (args.automatic and automatic_apply())
        print(f"GOBLIN_RESEARCH_RETENTION_MODE mode={'apply' if apply else 'preview'}", flush=True)
        token = args.credential_file.read_text().strip()
        failed = maintain(lambda: remote.RemoteStore(remote.GitHub(token)),
                          capture.SOURCES, apply=apply)
        # Disk pressure must not prevent a verified cleanup or publication.
        blocked = report_disk(paths)
        return 1 if failed else 75 if blocked else 0
    except Exception as exc:
        print(f"GOBLIN_RESEARCH_MAINTENANCE_FAILED type={type(exc).__name__}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
