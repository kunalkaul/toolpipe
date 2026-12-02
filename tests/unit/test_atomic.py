"""Atomic filesystem write tests."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from toolpipe.utils import atomic


def test_write_text_atomic_replaces_existing_file(tmp_path: Path):
    target = tmp_path / "scope.json"
    target.write_text("old")
    atomic.write_text_atomic(target, "new")
    assert target.read_text() == "new"


def test_write_bytes_atomic_replaces_existing_file(tmp_path: Path):
    target = tmp_path / "blob"
    atomic.write_bytes_atomic(target, b"one")
    atomic.write_bytes_atomic(target, b"two")
    assert target.read_bytes() == b"two"


def test_failed_replace_keeps_previous_file_and_cleans_temp(tmp_path: Path, monkeypatch):
    target = tmp_path / "scope.json"
    target.write_text("old")

    def boom(*args, **kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr(atomic.os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        atomic.write_text_atomic(target, "new")

    assert target.read_text() == "old"
    assert list(tmp_path.glob(".tmp-*")) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_atomic_write_sets_private_mode(tmp_path: Path):
    target = tmp_path / "secret"
    atomic.write_text_atomic(target, "secret")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_atomic_write_tightens_existing_mode(tmp_path: Path):
    target = tmp_path / "secret"
    target.write_text("old")
    target.chmod(0o644)
    atomic.write_text_atomic(target, "new")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
