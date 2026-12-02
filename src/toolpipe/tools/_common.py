"""Shared helpers for ToolPipe control tools."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, TypeVar

from fastmcp.exceptions import ToolError

from toolpipe.errors import ToolPipeError
from toolpipe.models import ResultInfo

T = TypeVar("T")


def result_info_payload(info: ResultInfo) -> dict[str, Any]:
    """Stable metadata shape shared by inspect and lifecycle tools/CLI."""
    return {
        "ref": info.ref,
        "content_type": info.content_type,
        "size_bytes": info.size_bytes,
        "source_tool": info.source_tool,
        "source_server": info.source_server,
        "created_at": info.created_at,
        "expires_at": info.expires_at,
        "pinned": info.pinned,
        "preview": json.loads(info.preview_json) if info.preview_json else None,
    }


def translate_errors(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """Map internal ToolPipe errors to concise MCP ToolErrors."""

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> T:
        try:
            return await fn(*args, **kwargs)
        except ToolPipeError as e:
            raise ToolError(str(e)) from e

    return wrapper
