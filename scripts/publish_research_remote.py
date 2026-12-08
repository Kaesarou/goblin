#!/usr/bin/env python3
"""Bounded-memory GitHub publication, with no persistent local Git objects."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

if __package__:
    from . import publish_research_logs as capture
else:
    import publish_research_logs as capture

API = "https://api.github.com/repos/Kaesarou/goblin-logs"
PREFIX = "research/v1/"
SANDBOX_SOURCES = {
    broker: Path('/run/goblin-log-publisher/sources') / broker
    for broker in capture.SOURCES
}
SHA = re.compile(r"[0-9a-f]{40}")
MAX_RESPONSE = 24 * 1024 * 1024
MAX_BLOB_WRITES = 48
MAX_REQUESTS = 600
BATCH_SIZE = 12
READBACK_DELAYS = (0, 1, 2, 4, 8)


class WorkBudget(RuntimeError):
    """Continue from committed content-addressed blocks next cycle."""


class ReadbackError(RuntimeError):
    """Fixed diagnostic codes only; never include a path, payload or credential."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Unexpected GitHub redirect")


def git_sha(data: bytes) -> str:
    digest = hashlib.sha1(usedforsecurity=False)
    digest.update(f"blob {len(data)}\0".encode())
    digest.update(data)
    return digest.hexdigest()


def checked_sha(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Invalid Git object identifier")
    return value


class GitHub:
    def __init__(self, token: str):
        if not token or any(c.isspace() for c in token):
            raise ValueError("Invalid credential")
        self.token = token
        self.requests = 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, method: str, suffix: str, payload=None):
        self.requests += 1
        # Finish the current small object batch before reaching this limit.
        if self.requests > MAX_REQUESTS:
            raise WorkBudget("Request budget exhausted")
        request = urllib.request.Request(
            API + suffix,
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "goblin-research-publisher",
                "Cache-Control": "no-cache",
            },
        )
        with self.opener.open(request, timeout=60) as response:
            data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise ValueError("GitHub response exceeds memory budget")
        return json.loads(data)


class RemoteStore:
    """Commits only under research/v1; never updates a branch by force."""

    def __init__(self, api):
        self.api = api
        self.pending = {}
        self.trees = {}
        self.blob_writes = 0
        self._check_private()
        self.refresh()

    def _check_private(self):
        repo = self.api.request("GET", "")
        if repo.get("full_name") != "Kaesarou/goblin-logs" or repo.get("private") is not True:
            raise ValueError("Refusing non-private or unexpected repository")

    def refresh(self):
        head = self.api.request("GET", "/git/ref/heads/main")
        self.head = checked_sha(head["object"]["sha"])
        commit = self.api.request("GET", "/git/commits/" + self.head)
        self.root_tree = checked_sha(commit["tree"]["sha"])
        self.trees.clear()

    def _tree(self, sha):
        if sha not in self.trees:
            result = self.api.request("GET", "/git/trees/" + checked_sha(sha))
            if result.get("truncated"):
                raise ValueError("Incomplete remote tree")
            # A bounded cache: tree metadata only, never raw log content.
            if len(self.trees) >= 64:
                self.trees.clear()
            self.trees[sha] = {entry["path"]: entry for entry in result["tree"]}
        return self.trees[sha]

    def entry(self, path: str):
        parts = path.split("/")
        sha = self.root_tree
        for index, name in enumerate(parts):
            entry = self._tree(sha).get(name)
            if entry is None:
                return None
            if index == len(parts) - 1:
                if entry["type"] != "blob" or entry["mode"] != "100644":
                    raise ValueError("Unexpected remote file mode")
                return checked_sha(entry["sha"])
            if entry["type"] != "tree":
                raise ValueError("Unexpected remote directory type")
            sha = checked_sha(entry["sha"])
        raise ValueError("Invalid remote path")

    def read_blob(self, sha):
        data = self.api.request("GET", "/git/blobs/" + checked_sha(sha))
        if data.get("encoding") != "base64":
            raise ValueError("Unsupported GitHub encoding")
        content = base64.b64decode("".join(data["content"].split()), validate=True)
        if git_sha(content) != sha:
            raise ValueError("Remote Git blob integrity mismatch")
        return content

    def _stage(self, path: str, data: bytes, *, immutable: bool):
        if not path.startswith(PREFIX):
            raise ValueError("Refusing write outside research namespace")
        expected = git_sha(data)
        current = self.pending.get(path) or self.entry(path)
        if current == expected:
            return
        if current is not None and immutable:
            raise ValueError("Immutable object conflict")
        if self.blob_writes >= MAX_BLOB_WRITES or self.api.requests >= MAX_REQUESTS - 40:
            self.flush()
            raise WorkBudget("Publication batch complete")
        self._check_private()
        response = self.api.request("POST", "/git/blobs", {
            "content": base64.b64encode(data).decode("ascii"),
            "encoding": "base64",
        })
        if checked_sha(response["sha"]) != expected:
            raise ValueError("GitHub returned unexpected blob digest")
        self.blob_writes += 1
        self.pending[path] = expected
        if len(self.pending) >= BATCH_SIZE:
            self.flush()

    def put_chunk(self, data: bytes) -> str:
        if len(data) > capture.CHUNK_BYTES:
            raise ValueError("Chunk exceeds configured limit")
        digest = hashlib.sha256(data).hexdigest()
        self._stage(PREFIX + f"objects/{digest[:2]}/{digest}.bin", data, immutable=True)
        return digest

    def manifest(self, path, document, *, immutable):
        payload = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
        if len(payload) > capture.CHUNK_BYTES:
            raise ValueError("Manifest exceeds configured limit")
        self._stage(path, payload, immutable=immutable)
        self.flush()

    def flush(self):
        if not self.pending:
            return
        self._check_private()
        pending = dict(self.pending)
        tree = self.api.request("POST", "/git/trees", {
            "base_tree": self.root_tree,
            "tree": [{"path": p, "mode": "100644", "type": "blob", "sha": s}
                     for p, s in sorted(pending.items())],
        })
        commit = self.api.request("POST", "/git/commits", {
            "message": "Publish Goblin DEMO research objects",
            "tree": checked_sha(tree["sha"]),
            "parents": [self.head],
        })
        new_head = checked_sha(commit["sha"])
        # If another writer advanced main, a non-fast-forward is rejected.
        previous_head = self.head
        result = self.api.request("PATCH", "/git/refs/heads/main", {"sha": new_head, "force": False})
        if checked_sha(result["object"]["sha"]) != new_head:
            raise ReadbackError("PATCH_HEAD_MISMATCH")
        self._confirm_publication(previous_head, new_head, pending)
        self.pending.clear()

    def _confirm_publication(self, previous_head, expected_head, pending):
        # A successful PATCH can be followed by a stale GET of the ref or
        # tree. Retry only reads, never recreate the commit or force a ref.
        # An unrelated head is a competing writer, not a visibility delay.
        reason = "HEAD_NOT_VISIBLE"
        for attempt, delay in enumerate(READBACK_DELAYS, start=1):
            if delay:
                time.sleep(delay)
            self._check_private()
            self.refresh()
            if self.head == previous_head and self.head != expected_head:
                reason = "HEAD_NOT_VISIBLE"
            elif self.head != expected_head:
                raise ReadbackError("UNEXPECTED_REMOTE_HEAD")
            elif any(self.entry(path) != sha for path, sha in pending.items()):
                reason = "OBJECT_NOT_VISIBLE"
            else:
                if attempt > 1:
                    print(f"GOBLIN_RESEARCH_READBACK_RECOVERED attempts={attempt}", flush=True)
                return
            print(f"GOBLIN_RESEARCH_READBACK_RETRY reason={reason} attempt={attempt}", flush=True)
        raise ReadbackError(reason)


def collect_remote(store: RemoteStore, sources=None, *, sandbox=False, require_complete=False):
    if sources is None:
        sources = SANDBOX_SOURCES if sandbox else capture.SOURCES
    if sandbox and sources != SANDBOX_SOURCES:
        raise ValueError('Unexpected sandbox sources')
    # Prefer immutable generations across both brokers before live snapshots.
    for broker, root in sources.items():
        if broker not in capture.SOURCES:
            raise ValueError("Unsupported broker")
        if not root.exists():
            if sandbox:
                raise ValueError('Missing broker sandbox root')
            continue
        capture._safe_directory(root)
        archive = root / capture.ARCHIVE_NAME
        if not archive.exists() and not archive.is_symlink():
            continue
        capture._safe_directory(archive)
        if sandbox:
            # Optional bind source may be absent before the first rotation.
            # An empty placeholder is not an archive and is never published.
            mounted = any(mount == archive for mount, _ in capture._mounts())
            if not mounted and not any(archive.iterdir()):
                continue
            capture.require_readonly_mount(archive)
        for generation in sorted(archive.iterdir()):
            if generation.name == capture.RETENTION_TRASH:
                capture.validate_retention_trash(generation)
                continue
            if not re.fullmatch(rf"{broker}-\d{{8}}T\d{{6}}Z-[0-9a-f]{{32}}", generation.name):
                raise ValueError("Unexpected sealed generation")
            capture._safe_directory(generation)
            path = PREFIX + f"{broker}/sealed/{generation.name}/manifest.json"
            if store.entry(path) is not None:
                continue
            doc = capture.snapshot_tree(generation, store, sealed=True)
            store.manifest(path, {**doc, "broker": broker, "generation": generation.name},
                           immutable=True)
    for broker, root in sources.items():
        if not root.exists():
            continue
        logs = root / "logs"
        path = PREFIX + f"{broker}/active/manifest.json"
        if sandbox:
            capture.require_readonly_mount(logs)
        if logs.exists() or logs.is_symlink():
            try:
                doc = capture.snapshot_tree(logs, store, sealed=False, readonly_root_mount=sandbox)
            except (FileNotFoundError, capture.SnapshotChanged):
                if require_complete:
                    raise
                continue
            if require_complete and doc["omitted_unstable_files"]:
                raise capture.SnapshotChanged("Active snapshot omitted unstable files")
        else:
            doc = {"schema": 1, "state": "absent", "files": {}}
        store.manifest(path, {**doc, "broker": broker}, immutable=False)
    store.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--lock-file", required=True, type=Path)
    parser.add_argument("--sandbox-sources", action="store_true")
    parser.add_argument("--require-complete", action="store_true",
                        help="Return failure for incomplete publication or unstable snapshots")
    args = parser.parse_args()
    fd = None
    try:
        fd = os.open(args.lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        api = GitHub(args.credential_file.read_text().strip())
        store = RemoteStore(api)
        collect_remote(store, sandbox=args.sandbox_sources, require_complete=args.require_complete)
    except WorkBudget:
        print("GOBLIN_RESEARCH_PUBLICATION_PARTIAL retry_next_cycle=true", flush=True)
        return 75 if args.require_complete else 0
    except ReadbackError as exc:
        print(f"GOBLIN_RESEARCH_PUBLICATION_FAILED type=ReadbackError reason={exc.code}", flush=True)
        return 1
    except Exception as exc:
        # Never print token, raw payloads, or HTTP response bodies.
        status = f" status={exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
        print(f"GOBLIN_RESEARCH_PUBLICATION_FAILED type={type(exc).__name__}{status}", flush=True)
        return 1
    finally:
        if fd is not None:
            os.close(fd)
    print("GOBLIN_RESEARCH_PUBLICATION_OK", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
