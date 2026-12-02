"""Schema migration tests (0.1.1 PLAN §3.1)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from toolpipe.errors import ConfigurationError
from toolpipe.models import ResultSettings
from toolpipe.results import migrations
from toolpipe.results.migrations import SCHEMA_VERSION, current_version
from toolpipe.results.store import ResultStore
from toolpipe.utils.time import expires_iso, now_iso

# The exact schema shipped by ToolPipe 0.1.0 (pre-migration, no user_version).
V1_SCHEMA = """
CREATE TABLE results (
    ref TEXT PRIMARY KEY,
    blob_sha256 TEXT NOT NULL,
    blob_path TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    source_tool TEXT,
    source_server TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_accessed_at TEXT,
    access_count INTEGER NOT NULL DEFAULT 0,
    preview_json TEXT
);
CREATE TABLE blobs (
    sha256 TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    ref_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

REF = "res_v1fixture"


def _settings(storage: Path) -> ResultSettings:
    return ResultSettings(storage_dir=str(storage))


def _seed_v1(tmp_path: Path) -> tuple[Path, bytes]:
    """Create a real unversioned v1 store; return (storage dir, payload)."""
    storage = tmp_path / ".toolpipe"
    payload = json.dumps({"hello": "world"}).encode()
    sha = hashlib.sha256(payload).hexdigest()
    blob = storage / "blobs" / sha[:2] / sha[2:4] / sha
    blob.parent.mkdir(parents=True)
    blob.write_bytes(payload)

    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        db.executescript(V1_SCHEMA)
        db.execute(
            "INSERT INTO blobs(sha256, path, size_bytes, ref_count, created_at)"
            " VALUES(?, ?, ?, 1, ?)",
            (sha, str(blob), len(payload), now_iso()),
        )
        db.execute(
            "INSERT INTO results(ref, blob_sha256, blob_path, content_type, size_bytes,"
            " source_tool, source_server, created_at, expires_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                REF,
                sha,
                str(blob),
                "application/json",
                len(payload),
                "db_query",
                None,  # rows written before provenance existed stay valid
                now_iso(),
                expires_iso(3600),
            ),
        )
        db.execute("INSERT INTO counters(name, value) VALUES('virtualized_results', 7)")
        db.commit()
    finally:
        db.close()
    return storage, payload


def _inspect_db(storage: Path) -> tuple[int, set[str], set[str]]:
    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        version = current_version(db)
        columns = {row[1] for row in db.execute("PRAGMA table_info(results)")}
        indexes = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        return version, columns, indexes
    finally:
        db.close()


def test_v1_store_migrates_to_latest_without_data_loss(tmp_path: Path):
    storage, payload = _seed_v1(tmp_path)
    store = ResultStore(storage, _settings(storage))
    try:
        version, columns, indexes = _inspect_db(storage)
        assert version == SCHEMA_VERSION == 2
        assert "pinned" in columns
        assert {"idx_results_expires_at", "idx_results_blob_sha256"} <= indexes

        stored = store.get(REF)
        assert stored.source_tool == "db_query"
        assert stored.source_server is None
        assert stored.pinned is False
        assert store.read_bytes(REF) == payload
        assert store.get_counter("virtualized_results") == 7

        # New writes work in the migrated store.
        fresh = store.store(b"new", "text/plain", "tool")
        assert store.read_bytes(fresh.ref) == b"new"
    finally:
        store.close()


def test_reinitialization_is_idempotent(tmp_path: Path):
    storage, payload = _seed_v1(tmp_path)
    ResultStore(storage, _settings(storage)).close()
    store = ResultStore(storage, _settings(storage))
    try:
        assert _inspect_db(storage)[0] == SCHEMA_VERSION
        assert store.read_bytes(REF) == payload
    finally:
        store.close()


def test_new_store_starts_at_latest_version(tmp_path: Path):
    storage = tmp_path / ".toolpipe"
    store = ResultStore(storage, _settings(storage))
    try:
        version, columns, indexes = _inspect_db(storage)
        assert version == SCHEMA_VERSION
        assert "pinned" in columns
        assert {"idx_results_expires_at", "idx_results_blob_sha256"} <= indexes
    finally:
        store.close()


def test_newer_unsupported_schema_fails_clearly(tmp_path: Path):
    storage, _ = _seed_v1(tmp_path)
    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        db.commit()
    finally:
        db.close()

    with pytest.raises(ConfigurationError, match="newer than supported"):
        ResultStore(storage, _settings(storage))
    assert _inspect_db(storage)[0] == SCHEMA_VERSION + 1


def test_failed_migration_rolls_back_completely(tmp_path: Path):
    storage, payload = _seed_v1(tmp_path)
    # Give the v1 database a pinned column already, so the v1->v2 ALTER fails
    # partway through the migration.
    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        db.execute("ALTER TABLE results ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        db.execute("PRAGMA user_version = 1")
        db.commit()
    finally:
        db.close()

    with pytest.raises(sqlite3.OperationalError, match="duplicate column"):
        ResultStore(storage, _settings(storage))

    version, columns, indexes = _inspect_db(storage)
    assert version == 1
    assert "pinned" in columns
    assert "idx_results_expires_at" not in indexes
    assert "idx_results_blob_sha256" not in indexes

    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        row = db.execute("SELECT ref FROM results WHERE ref = ?", (REF,)).fetchone()
        assert row is not None
    finally:
        db.close()
    sha = hashlib.sha256(payload).hexdigest()
    assert (storage / "blobs" / sha[:2] / sha[2:4] / sha).exists()


def test_partial_migration_rolls_back_schema_changes(tmp_path: Path, monkeypatch):
    storage, payload = _seed_v1(tmp_path)
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (
            migrations.Migration(
                version=2,
                description="deliberately broken",
                statements=(
                    "ALTER TABLE results ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
                    "CREATE INDEX idx_results_expires_at ON results(expires_at)",
                    "NOT VALID SQL",
                ),
            ),
        ),
    )

    with pytest.raises(sqlite3.OperationalError):
        ResultStore(storage, _settings(storage))

    version, columns, indexes = _inspect_db(storage)
    assert version == 0
    assert "pinned" not in columns
    assert "idx_results_expires_at" not in indexes

    db = sqlite3.connect(storage / "toolpipe.db")
    try:
        row = db.execute("SELECT ref FROM results WHERE ref = ?", (REF,)).fetchone()
        assert row is not None
    finally:
        db.close()
    sha = hashlib.sha256(payload).hexdigest()
    assert (storage / "blobs" / sha[:2] / sha[2:4] / sha).exists()


def test_migrations_are_sequential():
    assert [m.version for m in migrations.MIGRATIONS] == list(range(2, SCHEMA_VERSION + 1))
