"""Concurrency and multi-manager store tests (0.1.1 PLAN §4)."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from toolpipe.errors import ResultExpiredError, ResultNotFoundError
from toolpipe.models import ResultSettings
from toolpipe.results.manager import ResultManager
from toolpipe.utils.time import expires_iso

ALLOWED_READ_ERRORS = (ResultExpiredError, ResultNotFoundError)


def _manager(tmp_path: Path, **overrides) -> ResultManager:
    settings = ResultSettings(storage_dir=str(tmp_path / ".toolpipe"), **overrides)
    return ResultManager.from_storage_dir(settings.storage_dir, settings)


def _assert_consistent(tmp_path: Path) -> None:
    """No negative refcounts, dangling rows, or metadata disagreement."""
    db = sqlite3.connect(tmp_path / ".toolpipe" / "toolpipe.db", timeout=30)
    try:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM blobs WHERE ref_count < 0").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT COUNT(*) FROM results r"
                " LEFT JOIN blobs b ON b.sha256 = r.blob_sha256"
                " WHERE b.sha256 IS NULL"
            ).fetchone()[0]
            == 0
        )
        mismatches = db.execute(
            "SELECT b.sha256, b.ref_count, COUNT(r.ref)"
            " FROM blobs b LEFT JOIN results r ON r.blob_sha256 = b.sha256"
            " GROUP BY b.sha256 HAVING b.ref_count != COUNT(r.ref)"
        ).fetchall()
        assert mismatches == []
        assert db.execute("SELECT COUNT(*) FROM blobs WHERE ref_count < 1").fetchone()[0] == 0
    finally:
        db.close()


def test_concurrent_stores_of_identical_payload(tmp_path: Path):
    m1, m2 = _manager(tmp_path), _manager(tmp_path)
    payload = b'{"same":"payload"}'
    count = 40

    def store(i: int):
        return (m1 if i % 2 else m2).store(payload, "application/json", "t")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(store, range(count)))
        assert len({r.ref for r in results}) == count
        assert len({r.blob_sha256 for r in results}) == 1

        db = sqlite3.connect(tmp_path / ".toolpipe" / "toolpipe.db", timeout=30)
        try:
            assert db.execute("SELECT ref_count FROM blobs").fetchone()[0] == count
            assert db.execute("SELECT COUNT(*) FROM results").fetchone()[0] == count
        finally:
            db.close()
        _assert_consistent(tmp_path)

        def release(i: int, ref: str) -> None:
            (m1 if i % 2 else m2).release(ref)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda pair: release(*pair), enumerate(r.ref for r in results)))
        blob_dir = tmp_path / ".toolpipe" / "blobs"
        assert [p for p in blob_dir.rglob("*") if p.is_file()] == []
        _assert_consistent(tmp_path)
    finally:
        m1.close()
        m2.close()


def test_concurrent_reads_and_releases(tmp_path: Path):
    m1, m2 = _manager(tmp_path), _manager(tmp_path)
    stored = [m1.store(f"payload-{i}".encode(), "text/plain", "t") for i in range(30)]
    to_release = {s.ref for s in stored[::2]}

    def read(ref: str) -> None:
        try:
            m2.get(ref)
        except ALLOWED_READ_ERRORS:
            pass

    def release(ref: str) -> None:
        try:
            m1.release(ref)
        except ResultNotFoundError:
            pass

    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(read, s.ref) for s in stored]
            futures += [pool.submit(release, ref) for ref in to_release]
            for f in futures:
                f.result()

        for s in stored:
            if s.ref in to_release:
                try:
                    m2.get(s.ref)
                except ALLOWED_READ_ERRORS:
                    pass
                else:  # pragma: no cover - the row must be gone
                    raise AssertionError("released result is still readable")
            else:
                assert m2.get(s.ref).size_bytes == s.size_bytes
        _assert_consistent(tmp_path)
    finally:
        m1.close()
        m2.close()


def test_cleanup_racing_reads(tmp_path: Path):
    m1, m2 = _manager(tmp_path), _manager(tmp_path)
    stored = [m1.store(f"expired-{i}".encode(), "text/plain", "t") for i in range(40)]
    db = sqlite3.connect(tmp_path / ".toolpipe" / "toolpipe.db", timeout=30)
    try:
        db.execute("UPDATE results SET expires_at = ?", (expires_iso(-1),))
        db.commit()
    finally:
        db.close()

    def cleanup(_: int) -> int:
        return m1.cleanup_expired()

    def read(ref: str) -> None:
        try:
            m2.get(ref)
        except ALLOWED_READ_ERRORS:
            pass

    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(cleanup, i) for i in range(4)]
            futures += [pool.submit(read, s.ref) for s in stored]
            for f in futures:
                f.result()
        assert m1.list_results() == []
        assert m1.stats()["stored_results"] == 0
        assert m2.stats()["stored_results"] == 0
        _assert_consistent(tmp_path)
    finally:
        m1.close()
        m2.close()


def test_pin_and_extend_racing_cleanup(tmp_path: Path):
    m1, m2 = _manager(tmp_path), _manager(tmp_path)
    stored = [m1.store(f"pinned-{i}".encode(), "text/plain", "t") for i in range(30)]
    pinned = stored[:15]
    for s in pinned:
        m1.pin(s.ref)

    db = sqlite3.connect(tmp_path / ".toolpipe" / "toolpipe.db", timeout=30)
    try:
        db.execute("UPDATE results SET expires_at = ?", (expires_iso(-1),))
        db.commit()
    finally:
        db.close()

    def extend(ref: str) -> None:
        m2.extend(ref, 3600)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(extend, s.ref) for s in pinned]
            cleanup_future = pool.submit(m1.cleanup_expired)
            for f in futures:
                f.result()
            cleanup_future.result()

        assert m1.stats()["pinned_results"] == len(pinned)
        for s in pinned:
            assert m2.get(s.ref).pinned is True
        for s in stored[len(pinned) :]:
            try:
                m2.get(s.ref)
            except ALLOWED_READ_ERRORS:
                pass
            else:  # pragma: no cover - unpinned expired rows must be gone
                raise AssertionError("expired unpinned result survived cleanup")
        _assert_consistent(tmp_path)
    finally:
        m1.close()
        m2.close()


def test_concurrent_counter_increments(tmp_path: Path):
    m1, m2 = _manager(tmp_path), _manager(tmp_path)
    per_thread = 100

    def bump(manager: ResultManager) -> None:
        for _ in range(per_thread):
            manager.incr_counter("concurrent_counter")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(bump, m1 if i % 2 else m2) for i in range(4)]
            for f in futures:
                f.result()
        assert m1._store.get_counter("concurrent_counter") == 4 * per_thread
        _assert_consistent(tmp_path)
    finally:
        m1.close()
        m2.close()
