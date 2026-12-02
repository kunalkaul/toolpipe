"""Result lifecycle controls: pin, unpin, extend."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from toolpipe.constants import CONTROL_TAG
from toolpipe.results.manager import ResultManager
from toolpipe.tools._common import result_info_payload, translate_errors


def register(mcp: FastMCP, manager: ResultManager) -> None:
    @mcp.tool(
        name="toolpipe_pin_result",
        tags={CONTROL_TAG},
        description="Pin a stored result so expiry and cleanup never remove it.",
    )
    @translate_errors
    async def toolpipe_pin_result(ref: str) -> dict[str, Any]:
        return result_info_payload(manager.pin(ref))

    @mcp.tool(
        name="toolpipe_unpin_result",
        tags={CONTROL_TAG},
        description="Unpin a stored result and restart its normal TTL from now.",
    )
    @translate_errors
    async def toolpipe_unpin_result(ref: str) -> dict[str, Any]:
        return result_info_payload(manager.unpin(ref))

    @mcp.tool(
        name="toolpipe_extend_result",
        tags={CONTROL_TAG},
        description="Extend a stored result's expiry by the given TTL in seconds.",
    )
    @translate_errors
    async def toolpipe_extend_result(ref: str, ttl_seconds: int) -> dict[str, Any]:
        return result_info_payload(manager.extend(ref, ttl_seconds))
