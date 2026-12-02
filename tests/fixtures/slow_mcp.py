"""Downstream server with a deliberately slow tool (fixture for timeout tests)."""

import asyncio

from fastmcp import FastMCP

mcp = FastMCP("Slow")


@mcp.tool
def fast(value: str) -> str:
    """Return the value immediately."""
    return value


@mcp.tool
async def slow(seconds: float) -> str:
    """Sleep for the requested number of seconds before answering."""
    await asyncio.sleep(seconds)
    return "done"


if __name__ == "__main__":
    mcp.run()
