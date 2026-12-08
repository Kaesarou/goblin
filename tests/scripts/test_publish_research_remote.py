import base64
import hashlib
import json
from pathlib import Path

import pytest

from scripts import publish_research_logs as capture
from scripts import publish_research_remote as remote


class FakeGitHub:
    """In-memory immutable Git object graph; no real API, token or network."""
    def __init__(self):
        self.requests = 0
        self.private = True
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.head = self.commit(self.tree({}), [])
        self.fail_patch = False

    def tree(self, paths):
        key = hashlib.sha1(json.dumps(paths, sort_keys=True).encode()).hexdigest()
        self.trees[key] = dict(paths)
        return key

    def commit(self, tree, parents):
        key = hashlib.sha1(json.dumps([tree, parents]).encode()).hexdigest()
        self.commits[key] = {"tree": {"sha": tree}, "parents": parents}
        return key

    def request(self, method, suffix, payload=None):
        self.requests += 1
        if suffix == "":
            return {"full_name": "Kaesarou/goblin-logs", "private": self.private}
        if suffix == "/git/ref/heads/main":
            return {"object": {"sha": self.head}}
        if method == "POST" and suffix == "/git/blobs":
            content = base64.b64decode(payload["content"])
            sha = remote.git_sha(content)
            self.blobs[sha] = content
            return {"sha": sha}
        if method == "GET" and suffix.startswith("/git/blobs/"):
            sha = suffix.rsplit("/", 1)[-1]
            return {"encoding": "base64", "content": base64.b64encode(self.blobs[sha]).decode()}
        if method == "GET" and suffix.startswith("/git/commits/"):
            return self.commits[suffix.rsplit("/", 1)[-1]]
        if method == "GET" and suffix.startswith("/git/trees/"):
            paths = self.trees[suffix.rsplit("/", 1)[-1]]
            entries = []
            children = {}
            for name, sha in paths.items():
                first, sep, rest = name.partition("/")
                if sep:
                    children.setdefault(first, {})[rest] = sha
                else:
                    entries.append({"path": first, "type": "blob", "mode": "100644", "sha": sha})
            for name, subtree in children.items():
                entries.append({"path": name, "type": "tree", "mode": "040000", "sha": self.tree(subtree)})
            return {"tree": entries, "truncated": False}
        if method == "POST" and suffix == "/git/trees":
            paths = dict(self.trees[payload["base_tree"]])
            for entry in payload["tree"]:
                assert entry["path"].startswith(remote.PREFIX)
                paths[entry["path"]] = entry["sha"]
            return {"sha": self.tree(paths)}
        if method == "POST" and suffix == "/git/commits":
            return {"sha": self.commit(payload["tree"], payload["parents"])}
        if method == "PATCH" and suffix == "/git/refs/heads/main":
            assert payload["force"] is False
            if self.fail_patch:
                raise OSError("synthetic outage")
            sha = payload["sha"]
            assert self.commits[sha]["parents"] == [self.head]
            self.head = sha
            return {"object": {"sha": sha}}
        raise AssertionError((method, suffix))


def source(tmp_path):
    root = tmp_path / "source"
    gen = "etoro_demo-20261208T100000Z-" + "a" * 32
    sealed = root / capture.ARCHIVE_NAME / gen
    sealed.mkdir(parents=True)
    (sealed / "candles.jsonl").write_bytes(b"0123456789")
    (root / "logs").mkdir()
    return root, gen


def test_private_required_before_writes():
    api = FakeGitHub()
    api.private = False
    with pytest.raises(ValueError, match="non-private"):
        remote.RemoteStore(api)
    assert not api.blobs


def test_remote_publication_readback_and_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "CHUNK_BYTES", 4)
    root, gen = source(tmp_path)
    api = FakeGitHub()
    # The tiny test chunk size is for data; manifests need their normal limit.
    original = remote.RemoteStore.manifest
    def manifest(self, path, doc, *, immutable):
        self._stage(path, json.dumps(doc, sort_keys=True).encode(), immutable=immutable)
        self.flush()
    monkeypatch.setattr(remote.RemoteStore, "manifest", manifest)
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    path = remote.PREFIX + f"etoro_demo/sealed/{gen}/manifest.json"
    document = json.loads(store.read_blob(store.entry(path)))
    entry = document["files"]["candles.jsonl"]
    restored = b"".join(store.read_blob(store.entry(remote.PREFIX + f"objects/{d[:2]}/{d}.bin"))
                        for d in entry["chunks"])
    assert restored == b"0123456789"
    head = api.head
    remote.collect_remote(remote.RemoteStore(api), {"etoro_demo": root})
    assert api.head == head
    assert (root / capture.ARCHIVE_NAME / gen / "candles.jsonl").exists()


def test_failed_push_keeps_source_and_manifest_unpublished(tmp_path):
    root, gen = source(tmp_path)
    api = FakeGitHub()
    api.fail_patch = True
    with pytest.raises(OSError):
        remote.collect_remote(remote.RemoteStore(api), {"etoro_demo": root})
    assert (root / capture.ARCHIVE_NAME / gen / "candles.jsonl").read_bytes() == b"0123456789"
    assert remote.RemoteStore(api).entry(remote.PREFIX + f"etoro_demo/sealed/{gen}/manifest.json") is None
    api.fail_patch = False
    remote.collect_remote(remote.RemoteStore(api), {"etoro_demo": root})


def test_budget_commits_progress_without_deleting_source(monkeypatch):
    monkeypatch.setattr(remote, "MAX_BLOB_WRITES", 2)
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    one = store.put_chunk(b"one")
    two = store.put_chunk(b"two")
    with pytest.raises(remote.WorkBudget):
        store.put_chunk(b"three")
    next_store = remote.RemoteStore(api)
    assert next_store.put_chunk(b"one") == one
    assert next_store.put_chunk(b"two") == two
    assert next_store.blob_writes == 0
    next_store.put_chunk(b"three")
    next_store.flush()
    assert next_store.blob_writes == 1


def test_immutable_conflict_refused():
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    path = remote.PREFIX + "sealed-test"
    store._stage(path, b"one", immutable=True)
    store.flush()
    with pytest.raises(ValueError, match="Immutable"):
        store._stage(path, b"two", immutable=True)



def test_remote_readback_rejects_missing_or_corrupt_chunks(tmp_path):
    from scripts import verify_research_remote as verifier

    root, gen = source(tmp_path)
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    doc, manifest, head = verifier.verify_remote(store, "etoro_demo", gen)
    assert head == api.head
    digest = doc["files"]["candles.jsonl"]["chunks"][0]
    sha = store.entry(remote.PREFIX + f"objects/{digest[:2]}/{digest}.bin")
    api.blobs[sha] = b"corrupt"
    with pytest.raises(ValueError):
        verifier.verify_remote(store, "etoro_demo", gen)


def test_retention_rejects_active_and_changed_local_files(tmp_path, monkeypatch):
    from scripts import verify_research_remote as verifier

    root, gen = source(tmp_path)
    (root.parent / ".deployment.lock").touch()
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    monkeypatch.setattr(verifier.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="active"):
        verifier.prune_verified(store, "etoro_demo", None, root=root)
    sealed = root / capture.ARCHIVE_NAME / gen
    (sealed / "candles.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="exactly"):
        verifier.prune_verified(store, "etoro_demo", gen, root=root)
    assert (sealed / "candles.jsonl").read_bytes() == b"changed"
    assert (root / "logs").exists()


def test_retention_requires_verified_remote_and_preserves_active(tmp_path, monkeypatch):
    from scripts import verify_research_remote as verifier

    root, gen = source(tmp_path)
    (root.parent / ".deployment.lock").touch()
    (root / "logs" / "active.jsonl").write_bytes(b"active")
    monkeypatch.setattr(verifier.os, "geteuid", lambda: 0)
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    sealed = root / capture.ARCHIVE_NAME / gen
    with pytest.raises(FileNotFoundError):
        verifier.prune_verified(store, "etoro_demo", gen, root=root)
    assert sealed.exists()
    remote.collect_remote(store, {"etoro_demo": root})
    assert verifier.prune_verified(store, "etoro_demo", gen, root=root)
    assert not sealed.exists()
    assert (root / "logs" / "active.jsonl").read_bytes() == b"active"
    assert not list((root / capture.ARCHIVE_NAME / verifier.TRASH).iterdir())


def test_interrupted_retention_rechecks_remote_before_retry(tmp_path, monkeypatch):
    import os
    from scripts import verify_research_remote as verifier

    root, gen = source(tmp_path)
    (root.parent / ".deployment.lock").touch()
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    monkeypatch.setattr(verifier.os, "geteuid", lambda: 0)
    # CI runs unprivileged; root ownership check is simulated only for
    # the test-created private tombstone directory.
    original_stat = Path.stat
    from types import SimpleNamespace
    def fake_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path.name == verifier.TRASH:
            return SimpleNamespace(st_uid=0, st_mode=result.st_mode)
        return result
    def interrupted(path):
        (path / "candles.jsonl").unlink()
        raise OSError("synthetic interrupted removal")
    with monkeypatch.context() as patch:
        patch.setattr(verifier.shutil, "rmtree", interrupted)
        interrupted.avoids_symlink_attacks = True
        with pytest.raises(OSError):
            verifier.prune_verified(store, "etoro_demo", gen, root=root)
    assert len(list((root / capture.ARCHIVE_NAME / verifier.TRASH).iterdir())) == 1
    monkeypatch.setattr(Path, "stat", fake_stat)
    assert verifier.prune_verified(store, "etoro_demo", gen, root=root)
    assert not list((root / capture.ARCHIVE_NAME / verifier.TRASH).iterdir())


def test_readonly_bind_root_is_explicit(tmp_path, monkeypatch):
    root = tmp_path / "logs"
    root.mkdir()
    (root / "log.jsonl").write_text("sample")
    class HashOnly:
        def put_chunk(self, data):
            return hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(capture, "_mounts", lambda: iter([(root, ["ro"])]))
    with pytest.raises(ValueError, match="mounted"):
        capture.snapshot_tree(root, HashOnly(), sealed=False)
    doc = capture.snapshot_tree(root, HashOnly(), sealed=False, readonly_root_mount=True)
    assert doc["files"]["log.jsonl"]["size"] == 6
    monkeypatch.setattr(capture, "_mounts", lambda: iter([(root, ["rw"])]))
    with pytest.raises(ValueError, match="read-only"):
        capture.snapshot_tree(root, HashOnly(), sealed=False, readonly_root_mount=True)
    monkeypatch.setattr(capture, "_mounts", lambda: iter([(root, ["ro"]), (root / "nested", ["ro"])]))
    with pytest.raises(ValueError, match="mounted"):
        capture.snapshot_tree(root, HashOnly(), sealed=False, readonly_root_mount=True)


def test_retention_preview_checks_local_and_remote_without_mutating(tmp_path, monkeypatch):
    from scripts import verify_research_remote as verifier

    root, gen = source(tmp_path)
    (root.parent / ".deployment.lock").touch()
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    monkeypatch.setattr(verifier.os, "geteuid", lambda: 0)
    assert verifier.prune_verified(store, "etoro_demo", gen, root=root, apply=False)
    assert (root / capture.ARCHIVE_NAME / gen / "candles.jsonl").read_bytes() == b"0123456789"
    assert not (root / capture.ARCHIVE_NAME / verifier.TRASH).exists()


@pytest.mark.parametrize("used,free,expected", [
    (69, 31, "OK"), (70, 30, "WARN"), (84, 16, "WARN"),
    (85, 15, "BLOCK"), (10, 4, "BLOCK"),
])
def test_maintenance_disk_thresholds(monkeypatch, used, free, expected):
    from scripts import research_archive_maintenance as maintenance
    from types import SimpleNamespace
    monkeypatch.setattr(maintenance.os, "statvfs", lambda _: SimpleNamespace(
        f_blocks=used + free, f_bfree=free, f_bavail=free, f_frsize=1024**3))
    assert maintenance.disk_status(Path("/"))[0] == expected


def test_maintenance_outage_and_preview_preserve_sources(tmp_path, monkeypatch):
    from scripts import research_archive_maintenance as maintenance
    from scripts import verify_research_remote as verifier
    root, gen = source(tmp_path)
    (root.parent / ".deployment.lock").touch()
    active = root / "logs" / "active.jsonl"
    active.write_text("active")
    monkeypatch.setattr(verifier.os, "geteuid", lambda: 0)
    api = FakeGitHub()
    factory = lambda: remote.RemoteStore(api)
    assert maintenance.maintain(factory, {"etoro_demo": root}, apply=True)
    sealed = root / capture.ARCHIVE_NAME / gen
    assert sealed.exists()
    remote.collect_remote(factory(), {"etoro_demo": root})
    assert not maintenance.maintain(factory, {"etoro_demo": root})
    assert sealed.exists()
    api.private = False
    assert maintenance.maintain(factory, {"etoro_demo": root}, apply=True)
    assert sealed.exists()
    api.private = True
    assert not maintenance.maintain(factory, {"etoro_demo": root}, apply=True)
    assert not sealed.exists()
    assert active.read_text() == "active"


def test_maintenance_bounded_oldest_first(tmp_path, monkeypatch):
    from scripts import research_archive_maintenance as maintenance
    from scripts import verify_research_remote as verifier
    root, gen = source(tmp_path)
    older = "etoro_demo-20261207T100000Z-" + "b" * 32
    (root / capture.ARCHIVE_NAME / older).mkdir()
    calls = []
    def verify(store, broker, generation, *, root, apply):
        calls.append((broker, generation, apply))
        return True
    monkeypatch.setattr(verifier, "prune_verified", verify)
    assert not maintenance.maintain(lambda: object(), {"etoro_demo": root})
    assert calls == [("etoro_demo", older, False)]


def test_strict_publication_rejects_unstable_active(tmp_path, monkeypatch):
    root, _ = source(tmp_path)
    api = FakeGitHub()
    original = capture.snapshot_tree
    def unstable(path, store, **kwargs):
        doc = original(path, store, **kwargs)
        if not kwargs["sealed"]:
            doc["omitted_unstable_files"] = ["unstable.jsonl"]
        return doc
    monkeypatch.setattr(capture, "snapshot_tree", unstable)
    with pytest.raises(capture.SnapshotChanged):
        remote.collect_remote(remote.RemoteStore(api), {"etoro_demo": root}, require_complete=True)
    assert remote.RemoteStore(api).entry(remote.PREFIX + "etoro_demo/active/manifest.json") is None


def test_strict_work_budget_is_not_success(tmp_path, monkeypatch):
    import sys
    token = tmp_path / "credential"
    token.write_text("test")
    monkeypatch.setattr(remote, "GitHub", lambda token: FakeGitHub())
    def exhausted(*args, **kwargs):
        raise remote.WorkBudget("synthetic")
    monkeypatch.setattr(remote, "collect_remote", exhausted)
    monkeypatch.setattr(sys, "argv", ["publisher", "--credential-file", str(token),
                                     "--lock-file", str(tmp_path / "lock"), "--require-complete"])
    assert remote.main() == 75


def test_deployment_readback_requires_current_active_generation(tmp_path):
    from scripts import verify_research_remote as verifier
    root, _ = source(tmp_path)
    (root / "logs" / "active.jsonl").write_text("active")
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root}, require_complete=True)
    doc, _, _ = verifier.verify_active_local(store, "etoro_demo", root=root)
    assert doc["state"] == "provisional"
    (root / "logs").rename(root / "previous")
    (root / "logs").mkdir()
    with pytest.raises(ValueError, match="different generation"):
        verifier.verify_active_local(store, "etoro_demo", root=root)


def test_deployment_readback_rejects_omitted_active_file(tmp_path):
    from scripts import verify_research_remote as verifier
    root, _ = source(tmp_path)
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    doc = capture.snapshot_tree(root / "logs", store, sealed=False)
    doc["omitted_unstable_files"] = ["unstable.jsonl"]
    store.manifest(remote.PREFIX + "etoro_demo/active/manifest.json",
                   {**doc, "broker": "etoro_demo"}, immutable=False)
    with pytest.raises(ValueError, match="Incomplete active"):
        verifier.verify_active_local(store, "etoro_demo", root=root)


def test_automatic_retention_requires_explicit_root_activation(tmp_path, monkeypatch):
    from scripts import research_archive_maintenance as maintenance
    marker = tmp_path / "enable"
    assert maintenance.automatic_apply(marker) is False
    marker.write_bytes(maintenance.ACTIVATION_CONTENT)
    marker.chmod(0o600)
    original = maintenance.os.fstat
    marker_stat = marker.stat()
    def root_stat(fd):
        st = original(fd)
        if (st.st_dev, st.st_ino) != (marker_stat.st_dev, marker_stat.st_ino):
            return st
        values = list(st)
        values[4] = 0  # st_uid, preserve the complete stat_result interface
        return maintenance.os.stat_result(values)
    monkeypatch.setattr(maintenance.os, "fstat", root_stat)
    assert maintenance.automatic_apply(marker) is True
    marker.chmod(0o644)
    with pytest.raises(ValueError, match="activation"):
        maintenance.automatic_apply(marker)
    marker.chmod(0o600)
    marker.write_text("invalid")
    with pytest.raises(ValueError, match="activation"):
        maintenance.automatic_apply(marker)
    marker.unlink()
    marker.symlink_to(tmp_path / "missing")
    with pytest.raises(OSError):
        maintenance.automatic_apply(marker)


def test_publisher_does_not_publish_private_tombstones(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import verify_research_remote as verifier
    from scripts import research_archive_maintenance as maintenance
    root, gen = source(tmp_path)
    trash = root / capture.ARCHIVE_NAME / verifier.TRASH
    trash.mkdir(mode=0o700)
    original_stat = Path.stat
    def root_stat(path, *args, **kwargs):
        st = original_stat(path, *args, **kwargs)
        if path == trash:
            return SimpleNamespace(st_uid=0, st_mode=st.st_mode)
        return st
    monkeypatch.setattr(Path, "stat", root_stat)
    tomb = trash / (gen + "--" + "b" * 40)
    tomb.mkdir()
    (tomb / "secret.jsonl").write_text("never republish tombstones")
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    remote.collect_remote(store, {"etoro_demo": root})
    assert remote.git_sha(b"never republish tombstones") not in api.blobs
    assert maintenance.candidates(root, "etoro_demo") == [gen]
    trash.chmod(0o755)
    with pytest.raises(ValueError, match="Unsafe retention"):
        remote.collect_remote(remote.RemoteStore(api), {"etoro_demo": root})


def test_legacy_tombstone_is_not_automatically_removed(tmp_path):
    from scripts import research_archive_maintenance as maintenance
    from scripts import verify_research_remote as verifier
    root, _ = source(tmp_path)
    legacy = root / verifier.TRASH
    legacy.mkdir()
    (legacy / "unreviewed").write_text("preserve")
    assert maintenance.maintain(lambda: object(), {"etoro_demo": root}, apply=True)
    assert (legacy / "unreviewed").read_text() == "preserve"


def test_publication_retries_stale_ref_without_rewriting(tmp_path, monkeypatch, capsys):
    class StaleRef(FakeGitHub):
        stale = 0
        patches = 0
        previous = None

        def request(self, method, suffix, payload=None):
            if method == "PATCH":
                self.previous = self.head
                result = super().request(method, suffix, payload)
                self.patches += 1
                self.stale = 2
                return result
            if suffix == "/git/ref/heads/main" and self.stale:
                self.stale -= 1
                self.requests += 1
                return {"object": {"sha": self.previous}}
            return super().request(method, suffix, payload)

    api = StaleRef()
    sleeps = []
    monkeypatch.setattr(remote.time, "sleep", sleeps.append)
    store = remote.RemoteStore(api)
    digest = store.put_chunk(b"data")
    store.flush()
    assert api.patches == 1
    assert sleeps == [1, 2]
    assert not store.pending
    assert store.entry(remote.PREFIX + f"objects/{digest[:2]}/{digest}.bin")
    assert "reason=HEAD_NOT_VISIBLE" in capsys.readouterr().out


def test_publication_retries_missing_object_visibility(monkeypatch, capsys):
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    store.put_chunk(b"data")
    original = store.entry
    calls = 0

    def stale_entry(path):
        nonlocal calls
        calls += 1
        return None if calls == 1 else original(path)

    monkeypatch.setattr(store, "entry", stale_entry)
    monkeypatch.setattr(remote.time, "sleep", lambda _: None)
    store.flush()
    assert calls == 2
    assert not store.pending
    assert "reason=OBJECT_NOT_VISIBLE" in capsys.readouterr().out


def test_persistent_mismatch_never_reports_success(monkeypatch):
    api = FakeGitHub()
    store = remote.RemoteStore(api)
    store.put_chunk(b"data")
    monkeypatch.setattr(store, "entry", lambda _: None)
    sleeps = []
    monkeypatch.setattr(remote.time, "sleep", sleeps.append)
    with pytest.raises(remote.ReadbackError, match="OBJECT_NOT_VISIBLE"):
        store.flush()
    assert sleeps == [1, 2, 4, 8]
    assert store.pending


def test_unrelated_remote_head_fails_without_retry(monkeypatch):
    class OtherWriter(FakeGitHub):
        def request(self, method, suffix, payload=None):
            result = super().request(method, suffix, payload)
            if method == "PATCH":
                self.head = self.commit(self.tree({"unrelated": "0" * 40}), [self.head])
            return result

    api = OtherWriter()
    store = remote.RemoteStore(api)
    store.put_chunk(b"data")
    sleeps = []
    monkeypatch.setattr(remote.time, "sleep", sleeps.append)
    with pytest.raises(remote.ReadbackError, match="UNEXPECTED_REMOTE_HEAD"):
        store.flush()
    assert not sleeps
    assert store.pending


def test_readback_failure_has_safe_diagnostic(monkeypatch, tmp_path, capsys):
    import sys

    token = tmp_path / "credential"
    token.write_text("test")
    monkeypatch.setattr(remote, "GitHub", lambda token: FakeGitHub())

    def fail(*args, **kwargs):
        raise remote.ReadbackError("HEAD_NOT_VISIBLE")

    monkeypatch.setattr(remote, "collect_remote", fail)
    monkeypatch.setattr(sys, "argv", ["publisher", "--credential-file", str(token),
                                     "--lock-file", str(tmp_path / "lock"), "--require-complete"])
    assert remote.main() == 1
    assert "reason=HEAD_NOT_VISIBLE" in capsys.readouterr().out
