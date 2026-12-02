"""Timeout settings: validation, config parsing, and scope persistence."""

import pytest

from toolpipe.config import load_config, validate_timeout
from toolpipe.errors import ConfigurationError, InvalidPipeTargetError
from toolpipe.models import ApprovalRecord, ServerConfig
from toolpipe.server.consent import ConsentStore, load_scope_file, workspace_scope_path
from toolpipe.server.registry import ServerRegistry


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: home)


@pytest.mark.parametrize("value", [1, 0.5, 120, 1e-3, 3.0])
def test_validate_timeout_accepts_positive_finite_numbers(value):
    assert validate_timeout(value, "x") == float(value)


def test_validate_timeout_none_means_unset():
    assert validate_timeout(None, "x") is None


@pytest.mark.parametrize(
    "value",
    [0, 0.0, -1, -0.5, float("nan"), float("inf"), float("-inf"), "fast", True, False, [1]],
)
def test_validate_timeout_rejects_invalid_values(value):
    with pytest.raises(ConfigurationError, match="positive"):
        validate_timeout(value, "[servers.x].timeout_seconds")


def _write(tmp_path, body: str) -> str:
    path = tmp_path / "toolpipe.toml"
    path.write_text(body)
    return str(path)


def test_config_without_timeouts_keeps_none(tmp_path):
    cfg = load_config(_write(tmp_path, '[servers.db]\ncommand = "uv"\n'))
    assert cfg.servers["db"].timeout_seconds is None
    assert cfg.servers["db"].init_timeout_seconds is None


def test_config_parses_timeouts(tmp_path):
    cfg = load_config(
        _write(
            tmp_path,
            '[servers.example]\ncommand = "example-mcp"\n'
            "timeout_seconds = 120\ninit_timeout_seconds = 30\n",
        )
    )
    assert cfg.servers["example"].timeout_seconds == 120.0
    assert cfg.servers["example"].init_timeout_seconds == 30.0


@pytest.mark.parametrize(
    "line",
    [
        "timeout_seconds = 0",
        "timeout_seconds = -5",
        "timeout_seconds = nan",
        "timeout_seconds = inf",
        'timeout_seconds = "soon"',
        "init_timeout_seconds = 0",
        "init_timeout_seconds = true",
    ],
)
def test_config_rejects_invalid_timeouts(tmp_path, line):
    with pytest.raises(ConfigurationError):
        load_config(_write(tmp_path, f'[servers.bad]\ncommand = "x"\n{line}\n'))


def test_scope_file_round_trips_timeouts(tmp_path):
    storage = tmp_path / ".toolpipe"
    store = ConsentStore(storage)
    store.grant(
        ServerConfig(
            name="db",
            command="db-mcp",
            timeout_seconds=45.0,
            init_timeout_seconds=5.0,
        ),
        "workspace",
    )
    reloaded = ConsentStore(storage).persisted_entry("db")
    assert reloaded is not None
    assert reloaded.timeout_seconds == 45.0
    assert reloaded.init_timeout_seconds == 5.0


def test_scope_file_without_timeouts_loads_as_unset(tmp_path):
    path = workspace_scope_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"servers": {"db": {"command": "db-mcp", "args": [], "url": null}}}')
    entry = load_scope_file(path).servers["db"]
    assert entry.timeout_seconds is None
    assert entry.init_timeout_seconds is None


def test_scope_file_skips_entry_with_invalid_timeout(tmp_path):
    path = workspace_scope_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"servers": {"bad": {"command": "x", "timeout_seconds": -1},'
        ' "good": {"command": "y", "timeout_seconds": 2}}}'
    )
    loaded = load_scope_file(path).servers
    assert "bad" not in loaded
    assert loaded["good"].timeout_seconds == 2.0


def test_approval_record_carries_timeouts_into_server_config():
    record = ApprovalRecord(
        name="db",
        scope="always",
        command="db-mcp",
        timeout_seconds=9.0,
        init_timeout_seconds=2.0,
    )
    config = record.to_server_config()
    assert config.timeout_seconds == 9.0
    assert config.init_timeout_seconds == 2.0


def test_validate_server_spec_rejects_bad_timeouts():
    from toolpipe.server.approval import validate_server_spec

    registry = ServerRegistry()
    with pytest.raises(InvalidPipeTargetError, match="positive"):
        validate_server_spec("db", "db-mcp", None, None, None, registry, timeout_seconds=0)
    assert not registry.is_known("db")

    config = validate_server_spec(
        "db", "db-mcp", None, None, None, registry, timeout_seconds=3, init_timeout_seconds=1
    )
    assert config.timeout_seconds == 3.0
    assert config.init_timeout_seconds == 1.0


def test_create_proxy_rejects_programmatic_zero_timeout():
    from toolpipe.server.registry import create_proxy

    with pytest.raises(ConfigurationError, match="positive"):
        create_proxy(ServerConfig(name="db", command="db-mcp", timeout_seconds=0))
