"""Automatic result virtualization middleware."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from mcp import types as mt
from mcp.types import TextContent

from toolpipe.errors import StorageLimitError, ToolPipeError
from toolpipe.models import ResultSettings, StoredResult
from toolpipe.results import codec
from toolpipe.results.manager import ResultManager
from toolpipe.results.preview import build_preview
from toolpipe.server.downstream import DownstreamTimeoutSource, is_call_timeout, timeout_message
from toolpipe.utils.sizes import format_bytes

logger = logging.getLogger(__name__)


def build_reference_tool_result(stored: StoredResult, preview: dict | None) -> ToolResult:
    """Build the compact upstream ToolResult for a stored payload."""
    structured = {
        "toolpipe": {
            "virtualized": True,
            "ref": stored.ref,
            "content_type": stored.content_type,
            "size_bytes": stored.size_bytes,
            "source_tool": stored.source_tool,
            "source_server": stored.source_server,
            "expires_at": stored.expires_at,
            "preview": preview if preview is not None else {},
        }
    }
    text = (
        "Large result virtualized by ToolPipe.\n"
        f"Reference: {stored.ref}\n"
        f"Size: {format_bytes(stored.size_bytes)}\n"
        "Use ToolPipe result tools to inspect, select, search, or pipe it."
    )
    return ToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
    )


class ResultVirtualizationMiddleware(Middleware):
    """Store oversized downstream results; return compact `res_*` references."""

    def __init__(
        self,
        manager: ResultManager,
        settings: ResultSettings,
        is_virtualizable: Callable[[str], bool] | None = None,
        owner_of: Callable[[str], str | None] | None = None,
        consume_one_shot: Callable[[str], Awaitable[bool]] | None = None,
        map_updater: Callable[[Sequence[Tool]], None] | None = None,
        policy_of: Callable[[str], str] | None = None,
        server_of: Callable[[str], str | None] | None = None,
        timeouts: DownstreamTimeoutSource | None = None,
    ) -> None:
        self._manager = manager
        self._settings = settings
        # Default skips ToolPipe control tools; the app passes a
        # registry-backed predicate for downstream-only virtualization.
        self._is_virtualizable = is_virtualizable or (lambda name: not name.startswith("toolpipe_"))
        self._owner_of = owner_of
        self._consume_one_shot = consume_one_shot
        self._map_updater = map_updater
        self._policy_of = policy_of
        self._server_of = server_of
        self._timeouts = timeouts

    async def on_list_tools(
        self,
        context: MiddlewareContext,
        call_next: CallNext,
    ):
        """Refresh the ownership map from listings (no extra spawn)."""
        tools = await call_next(context)
        if self._map_updater is not None:
            try:
                self._map_updater(tools)
            except Exception as e:  # noqa: BLE001 — map must never break listing
                logger.warning("tool map update failed: %s", e)
        return tools

    async def _consume_if_one_shot(self, tool_name: str) -> None:
        """Consume a one-shot consent grant once the downstream call has begun."""
        if self._consume_one_shot is None:
            return
        owner = self._server_for(tool_name)
        if owner is not None:
            await self._consume_one_shot(owner)

    def _server_for(self, tool_name: str) -> str | None:
        """Owning server: the exposed-tool map first, then longest-prefix match."""
        if self._owner_of is not None:
            owner = self._owner_of(tool_name)
            if owner is not None:
                return owner
        if self._server_of is not None:
            return self._server_of(tool_name)
        return None

    async def _classify_failure(
        self, tool_name: str, virtualizable: bool, exc: Exception
    ) -> ToolError | None:
        """Count a failed downstream call; return a timeout error, or None to re-raise.

        Each failed call is counted once here. Initialization timeouts consume
        nothing (the call was never forwarded). Call timeouts consume a one-shot
        grant because the downstream call did begin. Other errors keep their
        original exception and consume nothing.
        """
        server = self._server_for(tool_name)
        if (
            self._timeouts is not None
            and server is not None
            and self._timeouts.take_init_timeout(server)
        ):
            _, init_seconds = self._timeouts.timeouts_of(server)
            self._manager.incr_counter("downstream_timeouts")
            return ToolError(timeout_message(server, tool_name, "init", init_seconds))
        # Gate on the prefix-resolved server, not the exposed-tool map: a call can
        # arrive before any listing populated the map, and only downstream
        # servers can time out.
        if server is not None and is_call_timeout(exc):
            call_seconds = (
                self._timeouts.timeouts_of(server)[0] if self._timeouts is not None else None
            )
            self._manager.incr_counter("downstream_timeouts")
            await self._consume_if_one_shot(tool_name)
            return ToolError(timeout_message(server or "unknown", tool_name, "call", call_seconds))
        if virtualizable:
            self._manager.incr_counter("downstream_errors")
        return None

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name: str = context.message.name
        virtualizable = self._is_virtualizable(tool_name)
        server = self._server_for(tool_name)
        if self._timeouts is not None and server is not None:
            # Drop stale init-timeout flags from earlier listings so they cannot
            # be misreported against this call.
            self._timeouts.take_init_timeout(server)
        if virtualizable:
            self._manager.incr_counter("proxied_tool_calls")
        try:
            result = await call_next(context)
        except Exception as exc:
            timeout_error = await self._classify_failure(tool_name, virtualizable, exc)
            if timeout_error is None:
                raise
            raise timeout_error from exc

        if not virtualizable:
            return result
        if result.is_error:
            self._manager.incr_counter("downstream_errors")
            return result

        mode = self._policy_of(tool_name) if self._policy_of is not None else "auto"
        if mode == "never":
            await self._consume_if_one_shot(tool_name)
            return result

        normalized = codec.normalize(result)
        if not normalized.supported or normalized.payload is None:
            self._manager.incr_counter("unsupported_results")
            await self._consume_if_one_shot(tool_name)
            return result
        if mode != "always" and normalized.size_bytes <= self._settings.inline_max_bytes:
            await self._consume_if_one_shot(tool_name)
            return result

        assert normalized.content_type is not None
        # Provenance: the exposed-tool map is authoritative; fall back to the
        # registry's longest-prefix match for tools never listed yet.
        source_server = self._owner_of(tool_name) if self._owner_of is not None else None
        if source_server is None and self._server_of is not None:
            source_server = self._server_of(tool_name)
        try:
            preview = build_preview(
                normalized.preview_source,
                normalized.content_type,
                self._settings.preview_max_bytes,
            )
            stored = self._manager.store(
                payload=normalized.payload,
                content_type=normalized.content_type,
                source_tool=tool_name,
                source_server=source_server,
                preview=preview,
            )
        except StorageLimitError as e:
            # Fail loudly: silently returning the oversized payload would dump
            # it into LLM context — the exact case virtualization exists to
            # prevent. Never return a dangling reference either.
            self._manager.incr_counter("virtualization_failures")
            logger.warning("virtualization rejected tool=%s: %s", tool_name, e)
            raise ToolError(str(e)) from e
        except ToolPipeError as e:
            self._manager.incr_counter("virtualization_failures")
            logger.warning("virtualization skipped tool=%s: %s", tool_name, e)
            return result

        response = build_reference_tool_result(stored, preview)
        await self._consume_if_one_shot(tool_name)
        structured_bytes = len(json.dumps(response.structured_content, ensure_ascii=False).encode())
        text_bytes = sum(
            len(block.text.encode()) for block in response.content if isinstance(block, TextContent)
        )
        self._manager.incr_counter("reference_response_bytes", structured_bytes + text_bytes)
        logger.info("virtualized tool=%s ref=%s bytes=%d", tool_name, stored.ref, stored.size_bytes)
        return response
