"""Read-only integrity diagnostics for the result store and consent scope files.

Opening the database here never runs migrations, cleanup, counters, or
``PRAGMA journal_mode`` changes: the connection is read-only and no
``ResultStore`` or ``ConsentStore`` is constructed. Nothing is repaired.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from toolpipe.results.migrations import SCHEMA_VERSION
from toolpipe.results.store import blob_path_for


@dataclass
class DoctorReport:
    """Checks that ran and the problems they found. ``ok`` means no problems."""

    checks: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def check(self, label: str, problem: str | None = None) -> None:
        if problem is None:
            self.checks.append(f"PASS  {label}")
        else:
            self.checks.append(f"FAIL  {label}: {problem}")
            self.problems.append(f"{label}: {problem}")


def _read_only_uri(db_path: Path) -> str:
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _check_database(storage_dir: Path, report: DoctorReport) -> None:
    db_path = storage_dir / "toolpipe.db"
    if not db_path.exists():
        report.check("database", f"not found at {db_path}")
        return
    try:
        db = sqlite3.connect(_read_only_uri(db_path), uri=True)
    except sqlite3.Error as e:
        report.check("database accessible", str(e))
        return
    try:
        db.row_factory = sqlite3.Row
        report.check("database accessible")

        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            report.check(
                "schema version",
                f"database schema v{version} is newer than supported v{SCHEMA_VERSION}",
            )
        else:
            report.check(f"schema version v{version}")

        quick = db.execute("PRAGMA quick_check").fetchone()[0]
        report.check("sqlite quick_check", None if quick == "ok" else str(quick))

        _check_blobs(storage_dir, db, report)
    except sqlite3.Error as e:
        report.check("database read", str(e))
    finally:
        db.close()


def _check_blobs(storage_dir: Path, db: sqlite3.Connection, report: DoctorReport) -> None:
    blob_rows = db.execute("SELECT sha256, ref_count FROM blobs").fetchall()
    known = {row["sha256"] for row in blob_rows}

    missing = [
        row["sha256"]
        for row in blob_rows
        if not blob_path_for(storage_dir, row["sha256"]).is_file()
    ]
    report.check(
        "blob files referenced by metadata",
        None if not missing else f"{len(missing)} blob file(s) missing",
    )

    dangling = db.execute(
        "SELECT COUNT(*) FROM results WHERE blob_sha256 NOT IN (SELECT sha256 FROM blobs)"
    ).fetchone()[0]
    report.check(
        "results point at known blobs",
        None if dangling == 0 else f"{dangling} result row(s) reference no blob",
    )

    mismatched = db.execute(
        "SELECT b.sha256, b.ref_count, COUNT(r.ref) AS refs FROM blobs b"
        " LEFT JOIN results r ON r.blob_sha256 = b.sha256"
        " GROUP BY b.sha256 HAVING b.ref_count != COUNT(r.ref)"
    ).fetchall()
    report.check(
        "blob reference counts",
        None if not mismatched else f"{len(mismatched)} blob(s) with mismatched ref_count",
    )

    orphans = 0
    blobs_root = storage_dir / "blobs"
    if blobs_root.is_dir():
        for path in blobs_root.rglob("*"):
            if path.is_file() and path.name not in known:
                orphans += 1
    report.check(
        "orphaned blob files",
        None if orphans == 0 else f"{orphans} blob file(s) not referenced by metadata",
    )


def _check_scope_file(path: Path, report: DoctorReport) -> None:
    if not path.exists() or os.name != "posix":
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    label = f"scope file permissions ({path})"
    if mode & 0o077:
        report.check(label, f"mode {oct(mode)} allows group/other access; expected 0600")
    else:
        report.check(label)


def run_doctor(storage_dir: str | Path, scope_files: Sequence[Path]) -> DoctorReport:
    """Run every read-only check and return the report (never modifies state)."""
    report = DoctorReport()
    root = Path(storage_dir)
    _check_database(root, report)
    for path in scope_files:
        _check_scope_file(path, report)
    return report
