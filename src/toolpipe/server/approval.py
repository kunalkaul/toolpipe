"""First-use approval grants shared by pipe flow and management tools."""

from __future__ import annotations

import logging

from fastmcp import FastMCP

from toolpipe.config import resolve_server_config, validate_timeout
from toolpipe.errors import ConfigurationError, InvalidPipeTargetError
from toolpipe.models import CONSENT_SCOPES, ServerConfig
from toolpipe.server.consent import ConsentStore
from toolpipe.server.registry import ServerRegistry

logger = logging.getLogger(__name__)


def validate_server_spec(
    name: str,
    command: str | None,
    args: list[str] | None,
    url: str | None,
    env: dict[str, str] | None,
    registry: ServerRegistry,
    timeout_seconds: float | None = None,
    init_timeout_seconds: float | None = None,
) -> ServerConfig:
    """Validate a manual server spec like static config (fail fast)."""
    if name in registry.known_names():
        raise InvalidPipeTargetError(f"Server {name!r} is already registered.")
    if command is None and url is None:
        raise InvalidPipeTargetError(f"Server {name!r} needs 'command' or 'url'.")
    if command is not None and url is not None:
        raise InvalidPipeTargetError(f"Server {name!r} cannot set both.")
    args = args or []
    env = env or {}
    if command is not None and not isinstance(command, str):
        raise InvalidPipeTargetError(f"Server {name!r} command must be a string.")
    if url is not None and not isinstance(url, str):
        raise InvalidPipeTargetError(f"Server {name!r} url must be a string.")
    if not all(isinstance(a, str) for a in args):
        raise InvalidPipeTargetError(f"Server {name!r} args must be strings.")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise InvalidPipeTargetError(f"Server {name!r} env must be string key/values.")
    try:
        timeout = validate_timeout(timeout_seconds, f"Server {name!r} timeout_seconds")
        init_timeout = validate_timeout(
            init_timeout_seconds, f"Server {name!r} init_timeout_seconds"
        )
    except ConfigurationError as e:
        raise InvalidPipeTargetError(str(e)) from e
    config = ServerConfig(
        name=name,
        command=command,
        args=list(args),
        url=url,
        env=dict(env),
        timeout_seconds=timeout,
        init_timeout_seconds=init_timeout,
    )
    # Reuse registry naming rules (reserved `toolpipe`, non-empty).
    registry.register_known(config)
    return config


async def grant_and_mount(
    root: FastMCP,
    registry: ServerRegistry,
    consent: ConsentStore,
    name: str,
    scope: str,
) -> str:
    """Record a grant (persisting per scope) and mount; refresh the tool map."""
    # Prefer the raw persisted config so a re-approval cannot write resolved
    # secrets back to disk.
    config = consent.persisted_entry(name) or registry.known_config(name)
    if config is None:
        raise InvalidPipeTargetError(f"Unknown server: {name!r}.")
    if scope not in (*CONSENT_SCOPES,):
        raise InvalidPipeTargetError(f"Scope must be one of {list(CONSENT_SCOPES)}.")
    # Resolve before recording anything: a missing variable must not leave a
    # partial grant behind. The persisted config keeps ${VAR} unresolved.
    try:
        resolved = resolve_server_config(config)
    except ConfigurationError as e:
        raise InvalidPipeTargetError(f"Cannot approve '{name}': {e}")
    consent.grant(config, scope)
    registry.update_known(resolved)
    registry.approve(name, one_shot=(scope == "once"))
    # Mount only — no tool listing here, so approval alone spawns nothing.
    # The map fills on next tools/list (middleware hook) or routed call.
    registry.mount_server(root, name)
    logger.info("approved server '%s' scope=%s", name, scope)
    return scope


def describe_server(name: str, config: ServerConfig) -> str:
    if config.command is not None:
        return f"command `{config.command} {' '.join(config.args)}`".rstrip()
    return f"url {config.url}"
