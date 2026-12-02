"""Ordered SQLite schema migrations for the ToolPipe result store.

An unversioned 0.1.0 database reads ``PRAGMA user_version`` as 0 and is treated
as schema v1. New databases are created directly at ``SCHEMA_VERSION``.
Upgrades run in a single transaction and never delete results.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from toolpipe.errors import ConfigurationError

SCHEMA_VERSION = 2


@dataclass(frozen=True)
class Migration:
    """A single sequential schema upgrade."""

    version: int
    description: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=2,
        description="lifecycle metadata and supporting indexes",
        statements=(
            "ALTER TABLE results ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
            "CREATE INDEX IF NOT EXISTS idx_results_expires_at ON results(expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_results_blob_sha256 ON results(blob_sha256)",
        ),
    ),
)


def current_version(db: sqlite3.Connection) -> int:
    """Return the database schema version (0 for an unversioned store)."""
    row = db.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row is not None else 0


def has_results_table(db: sqlite3.Connection) -> bool:
    """Whether the database already contains a ToolPipe result store."""
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'results'"
    ).fetchone()
    return row is not None


def initialize(db: sqlite3.Connection, fresh_schema: str) -> None:
    """Create a new store or apply every pending migration atomically.

    Raises ``ConfigurationError`` when the database was written by a newer
    ToolPipe. A failed migration rolls back completely, leaving the previous
    schema version and every result row intact.
    """
    version = current_version(db)
    if version > SCHEMA_VERSION:
        raise ConfigurationError(
            f"ToolPipe database schema v{version} is newer than supported "
            f"v{SCHEMA_VERSION}. Upgrade ToolPipe to open this store."
        )
    if not has_results_table(db):
        db.executescript(fresh_schema)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.commit()
        return
    # An unversioned 0.1.0 store is schema v1.
    if version == 0:
        version = 1
    if version == SCHEMA_VERSION:
        return
    _apply_migrations(db, version)


def _apply_migrations(db: sqlite3.Connection, from_version: int) -> None:
    try:
        db.execute("BEGIN")
        for migration in MIGRATIONS:
            if migration.version <= from_version:
                continue
            if migration.version > SCHEMA_VERSION:
                break
            for statement in migration.statements:
                db.execute(statement)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
