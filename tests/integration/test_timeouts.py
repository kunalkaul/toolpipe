"""Downstream timeout behavior over real STDIO downstream servers."""

import json
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from toolpipe.models import ResultSettings, ServerConfig, ToolPipeConfig
from toolpipe.server.app import ToolPipeApp, create_app

FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Never read/write the developer's real ~/.toolpipe in tests."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: home)


def _slow(timeout: float | None = None, init: float | None = None, name="slow") -> ServerConfig:
    return ServerConfig(
        name=name,
        command=sys.executable,
        args=[str(FIXTURES / "slow_mcp.py")],
        timeout_seconds=timeout,
        init_timeout_seconds=init,
    )


def _hanging(init: float, name="hang") -> ServerConfig:
    # Never speaks MCP, so the initialization handshake can only time out.
    return ServerConfig(
        name=name,
        command=sys.executable,
        args=["-c", "import time; time.sleep(30)"],
        init_timeout_seconds=init,
    )


def _blob_files(storage: Path) -> list[Path]:
    blobs = storage / "blobs"
    return [p for p in blobs.rglob("*") if p.is_file()] if blobs.exists() else []


async def _app(tmp_path, servers=(), discovered=(), **result_kwargs) -> ToolPipeApp:
    settings = ResultSettings(storage_dir=str(tmp_path / ".toolpipe"), **result_kwargs)
    config = ToolPipeConfig(
        results=settings,
        servers={s.name: s for s in servers},
    )
    return await create_app(config, discovered=list(discovered))


async def test_configured_call_timeout_is_clear_and_stores_nothing(tmp_path):
    app = await _app(tmp_path, servers=[_slow(timeout=1.0)])
    try:
        async with Client(app.mcp) as client:
            with pytest.raises(ToolError) as exc:
                await client.call_tool("slow_slow", {"seconds": 5})
        message = str(exc.value)
        assert "'slow'" in message and "'slow_slow'" in message
        assert "timed out" in message
        # Arguments must never leak into the error text.
        assert "5" not in message

        stats = app.manager.stats()
        assert stats["downstream_timeouts"] == 1
        assert stats["downstream_errors"] == 0
        assert stats["proxied_tool_calls"] == 1
        assert stats["stored_results"] == 0
        assert stats["virtualized_results"] == 0
        assert _blob_files(tmp_path / ".toolpipe") == []
    finally:
        app.close()


async def test_server_without_timeout_settings_keeps_default_behavior(tmp_path):
    app = await _app(tmp_path, servers=[_slow()])
    try:
        async with Client(app.mcp) as client:
            result = await client.call_tool("slow_slow", {"seconds": 0.1})
        assert result.data == "done"
        assert app.manager.stats()["downstream_timeouts"] == 0
    finally:
        app.close()


async def test_init_timeout_names_server_and_tool(tmp_path):
    app = await _app(tmp_path, servers=[_hanging(init=1.0)])
    try:
        async with Client(app.mcp) as client:
            with pytest.raises(ToolError) as exc:
                await client.call_tool("hang_fast", {"value": "x"})
        message = str(exc.value)
        assert "'hang'" in message and "'hang_fast'" in message
        assert "did not finish initializing" in message
        assert "Unknown tool" not in message
        stats = app.manager.stats()
        assert stats["downstream_timeouts"] == 1
        assert stats["stored_results"] == 0
    finally:
        app.close()


async def test_one_shot_grant_consumed_after_call_timeout(tmp_path):
    app = await _app(tmp_path, discovered=[_slow(timeout=1.0)])
    try:
        async with Client(app.mcp) as client:
            await client.call_tool("toolpipe_approve_server", {"name": "slow", "scope": "once"})
            with pytest.raises(ToolError, match="timed out"):
                await client.call_tool("slow_slow", {"seconds": 5})
            # Consumption detaches the grant: unmounted, no longer one-shot, not
            # persisted, and its tools disappear from the listing.
            assert not app.registry.is_mounted("slow")
            assert not app.registry.is_one_shot("slow")
            assert not app.consent.is_granted("slow")
            assert "slow_slow" not in {t.name for t in await client.list_tools()}
    finally:
        app.close()


async def test_one_shot_grant_kept_after_init_timeout(tmp_path):
    app = await _app(tmp_path, discovered=[_hanging(init=1.0)])
    try:
        async with Client(app.mcp) as client:
            await client.call_tool("toolpipe_approve_server", {"name": "hang", "scope": "once"})
            with pytest.raises(ToolError, match="did not finish initializing"):
                await client.call_tool("hang_fast", {"value": "x"})
        # The call never reached the downstream server, so the grant survives.
        assert app.registry.is_approved("hang")
        assert app.registry.is_one_shot("hang")
    finally:
        app.close()


async def test_piped_call_timeout_is_clear_and_counted_once(tmp_path):
    app = await _app(tmp_path, servers=[_slow(timeout=1.0)])
    try:
        ref = app.manager.store(b'{"seconds": 5}', "application/json", "db_query").ref
        async with Client(app.mcp) as client:
            with pytest.raises(ToolError) as exc:
                await client.call_tool(
                    "toolpipe_pipe_result",
                    {"ref": ref, "target_tool": "slow_slow", "mapping": {"seconds": "seconds"}},
                )
        assert "'slow_slow'" in str(exc.value)
        assert "timed out" in str(exc.value)
        stats = app.manager.stats()
        assert stats["downstream_timeouts"] == 1
        assert stats["pipe_calls"] == 0
        assert stats["stored_results"] == 1  # only the seeded result
    finally:
        app.close()


async def test_storage_limit_rejection_is_counted(tmp_path):
    app = await _app(
        tmp_path,
        servers=[_slow()],
        inline_max_bytes=10,
        max_result_bytes=50,
    )
    try:
        async with Client(app.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("slow_fast", {"value": "x" * 200})
        stats = app.manager.stats()
        assert stats["virtualization_failures"] == 1
        assert stats["stored_results"] == 0
        assert _blob_files(tmp_path / ".toolpipe") == []
    finally:
        app.close()


async def test_add_server_accepts_and_rejects_timeouts(tmp_path):
    app = await _app(tmp_path)
    try:
        async with Client(app.mcp) as client:
            with pytest.raises(ToolError, match="positive"):
                await client.call_tool(
                    "toolpipe_add_server",
                    {
                        "name": "bad",
                        "command": sys.executable,
                        "args": [str(FIXTURES / "slow_mcp.py")],
                        "timeout_seconds": 0,
                    },
                )
            assert not app.registry.is_approved("bad")
            result = await client.call_tool(
                "toolpipe_add_server",
                {
                    "name": "slow",
                    "command": sys.executable,
                    "args": [str(FIXTURES / "slow_mcp.py")],
                    "scope": "session",
                    "timeout_seconds": 1.5,
                    "init_timeout_seconds": 10,
                },
            )
        assert result.structured_content is not None
        assert result.structured_content["approved"] is True
        config = app.registry.known_config("slow")
        assert config is not None
        assert config.timeout_seconds == 1.5
        assert config.init_timeout_seconds == 10.0
    finally:
        app.close()


async def test_persisted_timeouts_survive_restart(tmp_path):
    app = await _app(tmp_path, discovered=[_slow(timeout=7.0, init=3.0)])
    try:
        async with Client(app.mcp) as client:
            await client.call_tool(
                "toolpipe_approve_server", {"name": "slow", "scope": "workspace"}
            )
    finally:
        app.close()

    raw = json.loads((tmp_path / ".toolpipe" / "servers.json").read_text())
    assert raw["servers"]["slow"]["timeout_seconds"] == 7.0
    assert raw["servers"]["slow"]["init_timeout_seconds"] == 3.0

    restarted = await _app(tmp_path)
    try:
        config = restarted.registry.known_config("slow")
        assert config is not None
        assert config.timeout_seconds == 7.0
        assert config.init_timeout_seconds == 3.0
        assert restarted.registry.is_approved("slow")
    finally:
        restarted.close()
