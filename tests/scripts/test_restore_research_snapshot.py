import json

import pytest

from scripts import publish_research_logs as publisher
from scripts.restore_research_snapshot import restore


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "CHUNK_BYTES", 4)
    root = tmp_path / "source"
    generation = "etoro_demo-20261208T100000Z-" + "a" * 32
    sealed = root / publisher.ARCHIVE_NAME / generation
    sealed.mkdir(parents=True)
    (sealed / "candles.jsonl").write_bytes(b"0123456789")
    (sealed / "empty").touch()
    (root / "logs").mkdir()
    store = tmp_path / "store"
    publisher.collect(store, {"etoro_demo": root})
    return store, store / "etoro_demo/sealed" / generation / "manifest.json"


def test_restore_exact_bytes(snapshot, tmp_path):
    store, manifest = snapshot
    output = tmp_path / "restored"
    restore(store, manifest, output)
    assert (output / "candles.jsonl").read_bytes() == b"0123456789"
    assert (output / "empty").read_bytes() == b""
    with pytest.raises(ValueError):
        restore(store, manifest, output)


def test_corrupt_chunk_never_exposes_partial_restore(snapshot, tmp_path):
    store, manifest = snapshot
    digest = json.loads(manifest.read_text())["files"]["candles.jsonl"]["chunks"][1]
    (store / "objects" / digest[:2] / (digest + ".bin")).write_bytes(b"xxxx")
    output = tmp_path / "restored"
    with pytest.raises(ValueError):
        restore(store, manifest, output)
    assert not output.exists()


def test_path_traversal_is_refused(snapshot, tmp_path):
    store, manifest = snapshot
    doc = json.loads(manifest.read_text())
    doc["files"]["../escape"] = doc["files"]["empty"]
    manifest.write_text(json.dumps(doc))
    output = tmp_path / "restored"
    with pytest.raises(ValueError):
        restore(store, manifest, output)
    assert not output.exists()
    assert not (tmp_path / "escape").exists()


def test_provisional_is_opt_in(snapshot, tmp_path):
    store, _ = snapshot
    manifest = store / "etoro_demo/active/manifest.json"
    output = tmp_path / "restored"
    with pytest.raises(ValueError):
        restore(store, manifest, output)
    restore(store, manifest, output, allow_provisional=True)
    assert output.is_dir()
