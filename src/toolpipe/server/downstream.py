"""Downstream timeout classification and user-facing timeout messages.

Two stages can time out, and they are reported differently:

* **init** — the downstream initialization handshake did not finish within
  ``init_timeout_seconds``. The tool call was never forwarded, so a one-shot
  grant is *not* consumed.
* **call** — the downstream ``tools/call`` request was sent and no response
  arrived within ``timeout_seconds``. The call began, so a one-shot grant *is*
  consumed (the approval was spent on a real invocation).

No automatic retries happen at either stage.

Messages name the server and the exposed tool only. Arguments, payloads,
environment values, and downstream error text are never included.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol

from fastmcp.client import Client
from mcp import types as mt
from mcp.shared.exceptions import MCPError

TimeoutStage = Literal["init", "call"]


def _chain(exc: BaseException) -> list[BaseException]:
    """Exception and its cause/context chain (cycle-safe)."""
    out: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        out.append(current)
        current = current.__cause__ or current.__context__
    return out


def is_call_timeout(exc: BaseException) -> bool:
    """True when a downstream request was sent and timed out awaiting its response."""
    for link in _chain(exc):
        if isinstance(link, MCPError) and link.error.code == mt.REQUEST_TIMEOUT:
            return True
    return False


def is_init_timeout(exc: BaseException) -> bool:
    """True when the connection/handshake failed because a timeout elapsed."""
    return any(isinstance(link, TimeoutError) for link in _chain(exc))


def timeout_message(server: str, tool: str, stage: TimeoutStage, seconds: float | None) -> str:
    """Clear, argument-free message for a downstream timeout."""
    limit = f"{seconds:g}s" if seconds is not None else "the configured limit"
    if stage == "init":
        return (
            f"Downstream server '{server}' did not finish initializing within {limit} "
            f"(init_timeout_seconds), so tool '{tool}' was not run. "
            "ToolPipe does not retry automatically."
        )
    return (
        f"Downstream server '{server}' timed out after {limit} (timeout_seconds) "
        f"while running tool '{tool}'. ToolPipe does not retry automatically; "
        "the tool may still have partially run."
    )


class DownstreamTimeoutSource(Protocol):
    """What the virtualization middleware needs to describe downstream timeouts."""

    def take_init_timeout(self, name: str) -> bool:
        """Return and clear whether server ``name`` failed to initialize in time."""
        ...

    def timeouts_of(self, name: str) -> tuple[float | None, float | None]:
        """Return ``(timeout_seconds, init_timeout_seconds)`` for server ``name``."""
        ...


class ProxyClient(Client[Any]):
    """Downstream proxy client that reports initialization timeouts.

    ProxyProvider swallows connection failures during tool listing, so without
    this hook a server that never initializes would only surface as an
    ``Unknown tool`` error. The hook records the failure; the middleware turns it
    into a clear timeout error for the call that triggered it.
    """

    def __init__(
        self,
        transport: Any,
        *,
        server: str,
        on_init_timeout: Callable[[str], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(transport, **kwargs)
        self._server = server
        self._on_init_timeout = on_init_timeout

    async def __aenter__(self) -> Any:
        try:
            return await super().__aenter__()
        except BaseException as exc:
            if is_init_timeout(exc):
                self._on_init_timeout(self._server)
            raise
