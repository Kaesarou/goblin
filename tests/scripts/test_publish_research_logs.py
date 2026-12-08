import hashlib
import json
import os
from pathlib import Path

import pytest

from scripts import publish_research_logs as publisher


def read_manifest(path):
    return json.loads(path.read_text())


def test_sealed_and_live_are_separate_and_reconstructible(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "CHUNK_BYTES", 4)
    root = tmp_path / "source"
    live = root / "logs"
    live.mkdir(parents=True)
    sealed = root / publisher.ARCHIVE_NAME / ("etoro_demo-20261208T100000Z-" + "a" * 32)
    sealed.mkdir(parents=True)
    (live / "candles.jsonl").write_bytes(b"abcdefghij")
    (sealed / "candles.jsonl").write_bytes(b"abcdefgh")
    store = tmp_path / "store"
    publisher.collect(store, {"etoro_demo": root})
    active = read_manifest(store / "etoro_demo/active/manifest.json")
    final_path = store / "etoro_demo/sealed" / sealed.name / "manifest.json"
    final = read_manifest(final_path)
    assert active["state"] == "provisional"
    assert final["state"] == "sealed"
    assert final["broker"] == "etoro_demo"
    assert active["files"]["candles.jsonl"]["chunks"][:2] == final["files"]["candles.jsonl"]["chunks"]
    for document, expected in ((active, b"abcdefghij"), (final, b"abcdefgh")):
        entry = document["files"]["candles.jsonl"]
        restored = b"".join((store / "objects" / sha[:2] / (sha + ".bin")).read_bytes()
                            for sha in entry["chunks"])
        assert restored == expected
        assert hashlib.sha256(restored).hexdigest() == entry["sha256"]
    assert len(list((store / "objects").rglob("*.bin"))) == 3
    previous = final_path.read_bytes()
    (live / "candles.jsonl").write_bytes(b"abcdefghijk")
    publisher.collect(store, {"etoro_demo": root})
    assert final_path.read_bytes() == previous
    assert (sealed / "candles.jsonl").read_bytes() == b"abcdefgh"


def test_broker_namespaces_do_not_mix(tmp_path):
    roots = {}
    for broker in publisher.SOURCES:
        root = tmp_path / broker
        (root / "logs").mkdir(parents=True)
        (root / "logs" / "manifest.json").write_text(broker)
        roots[broker] = root
    store = tmp_path / "store"
    publisher.collect(store, roots)
    for broker in roots:
        assert read_manifest(store / broker / "active/manifest.json")["broker"] == broker


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_links_are_not_published(tmp_path, kind):
    source = tmp_path / "source"
    source.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"synthetic private state")
    if kind == "symlink":
        (source / "entry").symlink_to(secret)
    else:
        os.link(secret, source / "entry")
    with pytest.raises((ValueError, OSError)):
        publisher.snapshot_tree(source, tmp_path / "store", sealed=True)
    assert not list((tmp_path / "store").rglob("*.bin"))


def test_corrupt_chunk_fails_closed(tmp_path):
    digest = publisher._put_chunk(tmp_path, b"data")
    (tmp_path / "objects" / digest[:2] / (digest + ".bin")).write_bytes(b"evil")
    with pytest.raises(ValueError, match="Corrupt"):
        publisher._put_chunk(tmp_path, b"data")


def test_active_rotation_does_not_replace_previous_manifest(tmp_path, monkeypatch):
    root = tmp_path / "source"
    (root / "logs").mkdir(parents=True)
    store = tmp_path / "store"
    publisher.collect(store, {"etoro_demo": root})
    target = store / "etoro_demo/active/manifest.json"
    previous = target.read_bytes()
    def rotated(*args, **kwargs):
        raise publisher.SnapshotChanged("rotated")
    monkeypatch.setattr(publisher, "snapshot_tree", rotated)
    publisher.collect(store, {"etoro_demo": root})
    assert target.read_bytes() == previous


def test_no_active_logs_is_explicit(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    store = tmp_path / "store"
    publisher.collect(store, {"alpaca_demo": root})
    assert read_manifest(store / "alpaca_demo/active/manifest.json")["state"] == "absent"
