"""Atomic filesystem writes."""

from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_POSIX = os.name == "posix"
STALE_TEMP_SECONDS = 3600


def cleanup_stale_temps(root: str | Path, max_age_seconds: float = STALE_TEMP_SECONDS) -> int:
    """Remove abandoned ``.tmp-*`` files older than ``max_age_seconds``.

    Atomic writes use unique temp names and clean up on failure; a hard crash
    can still leave one behind. The age threshold keeps a second live writer's
    in-progress temp file safe.
    """
    root = Path(root)
    if not root.exists():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for path in root.rglob(".tmp-*"):
        try:
            if path.is_file() and path.stat().st_mtime <= cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _fsync_parent(path: Path) -> None:
    """Best-effort fsync of a directory so the rename survives a crash."""
    if not _POSIX:
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: str | Path, data: bytes, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            if _POSIX:
                try:
                    os.fchmod(f.fileno(), mode)
                except OSError as e:
                    logger.warning("could not set permissions on %s: %s", tmp_name, e)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        _fsync_parent(path.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_bytes_atomic(path: str | Path, data: bytes) -> None:
    """Write bytes atomically via a unique temp file + fsync + replace."""
    _write_atomic(path, data)


def write_text_atomic(path: str | Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically (UTF-8 by default)."""
    _write_atomic(path, text.encode(encoding))
