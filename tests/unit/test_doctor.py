"""Read-only doctor diagnostics, CLI exit codes, and cleanup/operational metrics."""

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from toolpipe.cli import main
from toolpipe.models import ResultSettings
from toolpipe.results.doctor import run_doctor
from toolpipe.results.manager import ResultManager
from toolpipe.results.store import blob_path_for


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: home)


def _populate(storage: Path) -> list[str]:
    manager = ResultManager.from_storage_dir(str(storage), ResultSettings(storage_dir=str(storage)))
    try:
        refs = [
            manager.store(b'{"a": 1}', "application/json", "t1").ref,
            manager.store(b'{"b": 2}', "application/json", "t2").ref,
            # Duplicate payload: shares a blob, so ref_count must reach 2.
            manager.store(b'{"a": 1}', "application/json", "t3").ref,
        ]
    finally:
        manager.close()
    return refs


def _db(storage: Path) -> sqlite3.Connection:
    return sqlite3.connect(storage / "toolpipe.db")


def _config(tmp_path: Path, storage: Path) -> str:
    cfg = tmp_path / "toolpipe.toml"
    cfg.write_text(f'[results]\nstorage_dir = "{storage}"\n')
    return str(cfg)


def test_healthy_store_passes_and_does_not_modify_database(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    db_path = storage / "toolpipe.db"
    before = db_path.read_bytes()

    report = run_doctor(storage, [])

    assert report.ok, report.problems
    assert db_path.read_bytes() == before


def test_missing_database_is_reported_and_not_created(tmp_path):
    storage = tmp_path / "absent"
    report = run_doctor(storage, [])
    assert not report.ok
    assert not storage.exists()


def test_missing_blob_file_is_reported(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    db = _db(storage)
    sha = db.execute("SELECT sha256 FROM blobs ORDER BY sha256 LIMIT 1").fetchone()[0]
    db.close()
    blob_path_for(storage, sha).unlink()

    report = run_doctor(storage, [])

    assert not report.ok
    assert any("missing" in p for p in report.problems)


def test_orphaned_blob_file_is_reported(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    orphan = blob_path_for(storage, "ab" * 32)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"stray")

    report = run_doctor(storage, [])

    assert not report.ok
    assert any("orphaned" in p or "not referenced" in p for p in report.problems)
    assert orphan.exists()  # never deleted


def test_refcount_mismatch_is_reported_without_repair(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    db = _db(storage)
    db.execute("UPDATE blobs SET ref_count = 99")
    db.commit()
    db.close()

    report = run_doctor(storage, [])

    assert not report.ok
    assert any("ref_count" in p for p in report.problems)
    check = _db(storage)
    assert check.execute("SELECT DISTINCT ref_count FROM blobs").fetchall() == [(99,)]
    check.close()


def test_newer_schema_is_reported(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    db = _db(storage)
    db.execute("PRAGMA user_version = 99")
    db.commit()
    db.close()

    report = run_doctor(storage, [])

    assert not report.ok
    assert any("newer than supported" in p for p in report.problems)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits only")
def test_insecure_scope_file_permissions_are_reported(tmp_path):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    scope = storage / "servers.json"
    scope.write_text('{"servers": {}}')
    scope.chmod(0o644)

    report = run_doctor(storage, [scope])
    assert not report.ok
    assert any("permissions" in p for p in report.problems)
    assert stat.S_IMODE(scope.stat().st_mode) == 0o644  # not repaired

    scope.chmod(0o600)
    assert run_doctor(storage, [scope]).ok


def test_cli_doctor_exit_codes(tmp_path, capsys):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    cfg = _config(tmp_path, storage)

    main(["doctor", "--config", cfg])  # healthy: returns normally
    assert "no integrity problems" in capsys.readouterr().out

    db = _db(storage)
    db.execute("UPDATE blobs SET ref_count = 99")
    db.commit()
    db.close()
    with pytest.raises(SystemExit) as exc:
        main(["doctor", "--config", cfg])
    assert exc.value.code == 1
    assert "problem" in capsys.readouterr().out


def test_cli_doctor_on_missing_store_exits_nonzero_without_creating_it(tmp_path):
    storage = tmp_path / "never-created"
    with pytest.raises(SystemExit) as exc:
        main(["doctor", "--config", _config(tmp_path, storage)])
    assert exc.value.code == 1
    assert not storage.exists()


def test_cleanup_metrics_count_runs_and_removals(tmp_path):
    settings = ResultSettings(storage_dir=str(tmp_path / ".tp"), ttl_seconds=0)
    manager = ResultManager.from_storage_dir(settings.storage_dir, settings)
    try:
        manager.store(b'{"a": 1}', "application/json", "t")
        assert manager.cleanup_expired() == 1
        stats = manager.stats()
        assert stats["cleanup_runs"] == 1
        assert stats["cleanup_failures"] == 0
        assert stats["cleaned_results"] == 1
        assert stats["expired_results"] == 1

        # Store-time cleanup removes expired rows too and must be counted.
        manager.store(b'{"b": 2}', "application/json", "t")
        manager.store(b'{"c": 3}', "application/json", "t")
        stats = manager.stats()
        assert stats["cleaned_results"] == 2
        assert stats["cleanup_runs"] == 1
    finally:
        manager.close()


def test_cleanup_failure_is_counted_and_reraised(tmp_path):
    settings = ResultSettings(storage_dir=str(tmp_path / ".tp"))
    manager = ResultManager.from_storage_dir(settings.storage_dir, settings)
    try:

        def boom() -> int:
            raise RuntimeError("disk on fire")

        manager._store.cleanup_expired = boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="disk on fire"):
            manager.cleanup_expired()
        stats = manager.stats()
        assert stats["cleanup_runs"] == 1
        assert stats["cleanup_failures"] == 1
    finally:
        manager.close()


def test_stats_expose_operational_metrics_and_current_state(tmp_path):
    settings = ResultSettings(storage_dir=str(tmp_path / ".tp"))
    manager = ResultManager.from_storage_dir(settings.storage_dir, settings)
    try:
        stored = manager.store(b'{"a": 1}', "application/json", "t")
        manager.pin(stored.ref)
        manager.incr_counter("unsupported_results")
        manager.incr_counter("downstream_timeouts")
        manager.incr_counter("downstream_errors")
        manager.incr_counter("virtualization_failures")
        stats = manager.stats()
        assert stats["unsupported_results"] == 1
        assert stats["downstream_timeouts"] == 1
        assert stats["downstream_errors"] == 1
        assert stats["virtualization_failures"] == 1
        assert stats["pinned_results"] == 1
        assert stats["stored_results"] == 1
        assert stats["current_storage_bytes"] == len(b'{"a": 1}')
        for key in ("cleanup_runs", "cleanup_failures", "cleaned_results"):
            assert key in stats
    finally:
        manager.close()


def test_cli_stats_prints_operational_metrics(tmp_path, capsys):
    storage = tmp_path / ".toolpipe"
    _populate(storage)
    main(["stats", "--config", _config(tmp_path, storage)])
    out = capsys.readouterr().out
    for label in (
        "Unsupported results:",
        "Virtualization failures:",
        "Downstream errors:",
        "Downstream timeouts:",
        "Cleaned results:",
        "Cleanup runs:",
        "Cleanup failures:",
    ):
        assert label in out
