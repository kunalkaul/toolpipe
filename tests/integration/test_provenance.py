"""Result provenance: source_server/source_tool for virtualized results."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastmcp import Client

from toolpipe.config import load_config
from toolpipe.server.app import create_app

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _write_config(tmp_path: Path, servers: list[str]) -> Path:
    fixture = FIXTURES / "echo_a_mcp.py"
    blocks = "\n".join(
        f'[servers.{name}]\ncommand = "{sys.executable}"\nargs = ["{fixture}"]\n'
        for name in servers
    )
    cfg_file = tmp_path / "toolpipe.toml"
    cfg_file.write_text(f'[results]\nstorage_dir = "{tmp_path / ".toolpipe"}"\n\n{blocks}')
    return cfg_file


async def test_overlapping_namespaces_record_the_owning_server(tmp_path: Path):
    cfg_file = _write_config(tmp_path, ["echo", "echo_a"])
    app = await create_app(load_config(cfg_file))
    try:
        async with Client(app.mcp) as client:
            plain = await client.call_tool("echo_big_payload", {"size_kb": 64})
            nested = await client.call_tool("echo_a_big_payload", {"size_kb": 64})

        assert plain.structured_content is not None
        assert nested.structured_content is not None
        plain_env = plain.structured_content["toolpipe"]
        nested_env = nested.structured_content["toolpipe"]

        # Longest-prefix ownership: echo_a wins over echo.
        assert plain_env["source_server"] == "echo"
        assert nested_env["source_server"] == "echo_a"

        assert app.manager.inspect(plain_env["ref"]).source_server == "echo"
        assert app.manager.inspect(nested_env["ref"]).source_server == "echo_a"
        assert app.manager.inspect(nested_env["ref"]).source_tool == "echo_a_big_payload"
    finally:
        app.close()


async def test_selection_preserves_provenance_on_derived_reference(tmp_path: Path):
    cfg_file = _write_config(tmp_path, ["echo_a"])
    app = await create_app(load_config(cfg_file))
    try:
        async with Client(app.mcp) as client:
            result = await client.call_tool("echo_a_big_payload", {"size_kb": 64})
            assert result.structured_content is not None
            ref = result.structured_content["toolpipe"]["ref"]
            selected = await client.call_tool(
                "toolpipe_select_result", {"ref": ref, "expression": "blob"}
            )

        assert selected.structured_content is not None
        selection = selected.structured_content
        assert selection["virtualized"] is True

        child = app.manager.get(selection["ref"])
        parent = app.manager.get(ref)
        assert child.source_server == parent.source_server == "echo_a"
        assert child.source_tool == parent.source_tool == "echo_a_big_payload"

        payload = json.loads(app.manager._store.read_bytes(selection["ref"]).decode())
        assert isinstance(payload, str)
        assert len(payload) == 64 * 1024
    finally:
        app.close()
