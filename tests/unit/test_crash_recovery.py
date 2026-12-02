"""Crash/filesystem recovery tests (0.1.1 PLAN §4)."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

import toolpipe.results.store as store_mod
from toolpipe.models import ResultSettings
from toolpipe.results.manager import ResultManager
from toolpipe.server.consent import ConsentStore, workspace_scope_path


def _manager(tmp_path: Path, **overrides) -> ResultManager:
    settings = ResultSettings(storage_dir=str(tmp_path / ".toolpipe"), **overrides)
    return ResultManager.from_storage_dir(settings.storage_dir, settings)


def test_stale_temp_files_removed_at_startup(tmp_path: Path):
    storage = tmp_path / ".toolpipe"
    nested = storage / "blobs" / "ab" / "cd"
    nested.mkdir(parents=True)
    stale = [storage / ".tmp-old", nested / ".tmp-nested"]
    for path in stale:
        path.write_text("abandoned")
        old = time.time() - 7200
        os.utime(path, (old, old))
    active = storage / ".tmp-active"
    active.write_text("live writer")

    mgr = _manager(tmp_path)
    try:
        assert all(not path.exists() for path in stale)
        assert active.exists()  # too new to be considered abandoned
        assert mgr._store.active_count() == 0
    finally:
        mgr.close()


def test_interrupted_blob_replace_leaves_no_state(tmp_path: Path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(store_mod.atomic.os, "replace", boom)
    mgr = _manager(tmp_path)
    try:
        with pytest.raises(OSError, match="simulated crash"):
            mgr.store(b"payload", "text/plain", "t")
        assert mgr._store.active_count() == 0
        assert mgr._store.store_size_bytes() == 0
        storage = tmp_path / ".toolpipe"
        assert [p for p in (storage / "blobs").rglob("*") if p.is_file()] == []
        assert list(storage.rglob(".tmp-*")) == []
    finally:
        mgr.close()


def test_truncated_scope_file_is_ignored(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    storage = tmp_path / ".toolpipe"
    storage.mkdir()
    scope = workspace_scope_path(storage)
    scope.write_text('{"servers": {"broken":')

    store = ConsentStore(storage)
    assert store.persisted_entry("broken") is None
    assert store.workspace_entries() == {}

    # A later grant replaces the truncated file with valid JSON.
    from toolpipe.models import ServerConfig

    store.grant(ServerConfig(name="ok", command="cmd"), "workspace")
    assert '"ok"' in scope.read_text()


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permissions, non-root",
)
def test_read_only_storage_directory_fails_cleanly(tmp_path: Path):
    storage = tmp_path / ".toolpipe"
    storage.mkdir()
    storage.chmod(stat.S_IRUSR | stat.S_IXUSR)
    settings = ResultSettings(storage_dir=str(storage))
    try:
        with pytest.raises((sqlite3.Error, OSError)):
            store_mod.ResultStore(storage, settings)
    finally:
        storage.chmod(stat.S_IRWXU)


def test_interrupted_migration_keeps_previous_schema(tmp_path: Path, monkeypatch):
    """A migration failure must never leave a half-upgraded database."""
    from toolpipe.results import migrations

    storage = tmp_path / ".toolpipe"
    storage.mkdir()
    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        db.executescript(
            "CREATE TABLE results (ref TEXT PRIMARY KEY);"
            "CREATE TABLE blobs (sha256 TEXT PRIMARY KEY);"
            "CREATE TABLE counters (name TEXT PRIMARY KEY);"
        )
        db.execute("PRAGMA user_version = 1")
        db.commit()
    finally:
        db.close()

    class Broken:
        version = 2
        statements = ("ALTER TABLE results ADD COLUMN pinned INTEGER", "SELECT * FROM nope")

    monkeypatch.setattr(migrations, "MIGRATIONS", (Broken(),))
    with pytest.raises(sqlite3.Error):
        store_mod.ResultStore(storage, ResultSettings(storage_dir=str(storage)))

    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        assert int(db.execute("PRAGMA user_version").fetchone()[0]) == 1
        columns = {row[1] for row in db.execute("PRAGMA table_info(results)")}
        assert "pinned" not in columns
    finally:
        db.close()
