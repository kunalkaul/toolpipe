"""toolpipe_inspect_result: metadata + bounded preview for a stored result."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from toolpipe.constants import CONTROL_TAG
from toolpipe.results.manager import ResultManager
from toolpipe.tools._common import result_info_payload, translate_errors


def register(mcp: FastMCP, manager: ResultManager) -> None:
    @mcp.tool(
        name="toolpipe_inspect_result",
        tags={CONTROL_TAG},
        description="Show metadata and a bounded preview of a stored ToolPipe result reference.",
    )
    @translate_errors
    async def toolpipe_inspect_result(ref: str) -> dict[str, Any]:
        return result_info_payload(manager.inspect(ref))
