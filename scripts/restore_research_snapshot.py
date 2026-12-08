#!/usr/bin/env python3
"""Verify and restore a Goblin research manifest into a new directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath

HEX = re.compile(r"[0-9a-f]{64}")
MAX_CHUNK = 8 * 1024 * 1024


def _digest(value: object) -> str:
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError("Invalid SHA-256 digest")
    return value


def _regular(path: Path) -> None:
    if path.resolve() != path.absolute() or not path.is_file():
        raise ValueError("Unsafe or missing input file")


def restore(store: Path, manifest: Path, output: Path, *, allow_provisional: bool = False) -> None:
    store = store.absolute()
    manifest = manifest.absolute()
    output = output.absolute()
    if not manifest.is_relative_to(store):
        raise ValueError("Manifest must be inside the research store")
    _regular(manifest)
    if output.exists() or output.is_symlink() or output.parent.resolve() != output.parent:
        raise ValueError("Output must be new and have a safe existing parent")
    if not output.parent.is_dir():
        raise ValueError("Output parent must exist")
    doc = json.loads(manifest.read_text())
    if doc.get("schema") != 1:
        raise ValueError("Unsupported manifest schema")
    state = doc.get("state")
    if state != "sealed" and not (state == "provisional" and allow_provisional):
        raise ValueError("Only sealed snapshots are restored by default")
    if doc.get("broker") not in {"etoro_demo", "alpaca_demo"}:
        raise ValueError("Unexpected broker")
    chunk_size = doc["chunk_bytes"]
    if type(chunk_size) is not int or not 1 <= chunk_size <= MAX_CHUNK:
        raise ValueError("Invalid chunk size")
    stage = Path(tempfile.mkdtemp(prefix=".goblin-restore-", dir=output.parent))
    try:
        for relative, entry in sorted(doc["files"].items()):
            path = PurePosixPath(relative)
            if (not path.parts or path.is_absolute() or ".." in path.parts
                    or path.as_posix() != relative or "\\" in relative):
                raise ValueError("Unsafe relative log path")
            target = stage.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            size = entry["size"]
            if type(size) is not int or size < 0:
                raise ValueError("Invalid file length")
            chunks = entry["chunks"]
            if len(chunks) != (size + chunk_size - 1) // chunk_size:
                raise ValueError("Invalid chunk count")
            whole = hashlib.sha256()
            remaining = size
            with target.open("xb") as handle:
                for value in chunks:
                    digest = _digest(value)
                    source = store / "objects" / digest[:2] / (digest + ".bin")
                    _regular(source)
                    if source.stat().st_size != min(chunk_size, remaining):
                        raise ValueError("Chunk length mismatch")
                    block = source.read_bytes()
                    if hashlib.sha256(block).hexdigest() != digest:
                        raise ValueError("Chunk digest mismatch")
                    handle.write(block)
                    whole.update(block)
                    remaining -= len(block)
                if remaining or whole.hexdigest() != _digest(entry["sha256"]):
                    raise ValueError("File digest or length mismatch")
        if output.exists() or output.is_symlink():
            raise FileExistsError("Output appeared during restore")
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--allow-provisional", action="store_true")
    args = parser.parse_args()
    try:
        restore(args.store, args.manifest, args.output, allow_provisional=args.allow_provisional)
    except Exception as exc:
        print(f"GOBLIN_RESEARCH_RESTORE_FAILED type={type(exc).__name__}")
        return 1
    print("GOBLIN_RESEARCH_RESTORE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
