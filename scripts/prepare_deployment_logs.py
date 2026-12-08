"""Deployment-only log rotation. No broker access or trading-state mutation."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import shutil
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path

from app.config.settings import Settings
from app.runtime.storage_scope import STORAGE_SCOPE_VERSION

DATA_ROOT = Path("/app/data")
ARCHIVE_NAME = ".research-archive"
LOG_FIELDS = (
    "app_log_path", "journal_path", "market_log_path", "candle_journal_path",
    "errors_journal_path", "debug_decisions_journal_path", "daily_summary_path",
    "partial_daily_summary_path", "run_manifest_path",
)


def _inside(path: Path, directory: Path) -> bool:
    # Check both the configured pathname and its resolved target.
    return (Path(os.path.abspath(path)).is_relative_to(directory)
            or path.resolve().is_relative_to(directory))


def _mountpoints() -> tuple[Path, ...]:
    # Linux mountinfo identifies bind mounts too, including same-device mounts
    # that pathlib.is_mount() cannot reliably identify.
    with Path("/proc/self/mountinfo").open(encoding="utf-8", errors="surrogateescape") as handle:
        return tuple(
            Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4]))
            for line in handle
        )


def validate_log_directory(settings: Settings, data_root: Path = DATA_ROOT) -> Path:
    root = data_root.absolute()
    logs = root / "logs"
    if root.resolve() != root or not root.is_dir():
        raise ValueError("Expected a dedicated mounted data directory")
    if logs.is_symlink() or logs.resolve() != logs or logs.is_mount():
        raise ValueError("Refusing a symlinked or separately mounted logs directory")
    if logs.exists() and not logs.is_dir():
        raise ValueError("Logs path is not a directory")

    database = Path(settings.position_store_path)
    if database.absolute().parent != root or database.resolve().parent != root:
        raise ValueError("Expected SQLite in the dedicated data directory")
    # The storage marker is durable authority for the broker and database.
    marker = root / "runtime_storage.json"
    if marker.is_symlink():
        raise ValueError("Refusing symlinked runtime identity")
    if marker.exists():
        identity = json.loads(marker.read_text(encoding="utf-8"))
        if identity != {"version": STORAGE_SCOPE_VERSION, "broker": settings.broker, "database": database.name}:
            raise ValueError("Runtime storage identity does not match deployment broker/database")

    order_db = Path(f"{database}.{settings.broker}.orders.sqlite")
    persistent_paths = (
        database,
        order_db,
        *[Path(f"{db}{suffix}") for db in (database, order_db)
          for suffix in ("-wal", "-shm", "-journal")],
        Path(settings.instrument_id_cache_path),
        Path(settings.alpaca_instrument_id_cache_path),
        Path(os.environ.get("GOBLIN_RESTART_GUARD_PATH", "data/runtime_restart_guard.json")),
    )
    archive = root / ARCHIVE_NAME
    if any(_inside(path, logs) or _inside(path, archive) for path in persistent_paths):
        raise ValueError("Persistent runtime state overlaps logs or the research archive")

    for field in LOG_FIELDS:
        path = Path(getattr(settings, field))
        if not (Path(os.path.abspath(path)).is_relative_to(logs)
                and path.resolve().is_relative_to(logs)
                and path.resolve() != logs):
            raise ValueError("Configured log output is outside the dedicated logs directory")

    # Never delete through a nested mount (including a mounted single file).
    if any(mount.is_relative_to(logs) for mount in _mountpoints()):
        raise ValueError("Refusing a nested mount inside logs")
    if archive.is_symlink() or archive.resolve() != archive or (
        archive.exists() and not archive.is_dir()
    ):
        raise ValueError("Refusing an unsafe research archive directory")
    if any(mount.is_relative_to(archive) for mount in _mountpoints()):
        raise ValueError("Refusing a separately or nested mounted research archive")
    return logs


def _validate_archive_entries(logs: Path) -> None:
    def raise_error(error: OSError) -> None:
        raise error

    for directory, subdirs, files in os.walk(logs, followlinks=False, onerror=raise_error):
        for name in (*subdirs, *files):
            entry = Path(directory) / name
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Refusing to archive a link or non-regular log entry")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def reset_deployment_logs(settings: Settings, data_root: Path = DATA_ROOT) -> Path:
    logs = validate_log_directory(settings, data_root)
    # Same lease as RuntimeStorageScope. The old Compose service must already
    # have stopped; never rotate evidence while a second runtime holds this lease.
    lock_path = data_root / ".goblin-runtime.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        logs = validate_log_directory(settings, data_root)
        # A fresh Alpaca storage root must remain empty until its runtime
        # identity is established. An absent logs directory already has no
        # previous log entries; the runtime will create it itself.
        if not logs.exists():
            return logs
        if not any(logs.iterdir()):
            return logs
        _validate_archive_entries(logs)
        archive = data_root / ARCHIVE_NAME
        archive.mkdir(mode=0o700, exist_ok=True)
        validate_log_directory(settings, data_root)
        # Rename on the same filesystem: no second copy, no destructive cleanup.
        # If interrupted after rename, the complete old tree is already in the
        # spool; a later reset must never remove or overwrite that generation.
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = archive / f"{settings.broker}-{timestamp}-{uuid4().hex}"
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Archive generation already exists")
        original = logs.stat()
        logs.rename(destination)
        _sync_directory(archive)
        _sync_directory(data_root)
        logs.mkdir(mode=0o700)
        created = logs.stat()
        if (created.st_uid, created.st_gid) != (original.st_uid, original.st_gid):
            os.chown(logs, original.st_uid, original.st_gid)
        # Preserve directory permissions and supported Linux extended attributes,
        # including a configured default ACL for the independent publisher.
        shutil.copystat(destination, logs, follow_symlinks=False)
        _sync_directory(logs)
        _sync_directory(data_root)
        if any(logs.iterdir()):
            raise RuntimeError("Logs directory is not empty after rotation")
        return logs
    finally:
        os.close(lock_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "reset"))
    parser.add_argument("--broker", required=True, choices=("etoro_demo", "alpaca_demo"))
    args = parser.parse_args()
    try:
        settings = Settings(_env_file=None)
        if settings.broker != args.broker:
            raise ValueError("Deployment broker does not match runtime configuration")
        if args.mode == "validate":
            validate_log_directory(settings)
            print("GOBLIN_DEPLOYMENT_LOG_PATHS_VALID", flush=True)
        else:
            logs = reset_deployment_logs(settings)
            state = "directory" if logs.exists() else "absent"
            print(f"GOBLIN_DEPLOYMENT_LOGS_EMPTY broker={settings.broker} path={logs} entries=0 state={state}",
                  flush=True)
    except Exception:
        # Configuration validation errors can contain credentials.
        print("Goblin deployment log preparation failed; startup refused", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
