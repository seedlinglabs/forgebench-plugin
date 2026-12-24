"""A repository's variables stay in Claude's shell after ``cd``: each test exports them with no
project file in sight, the way a command Claude runs then finds them."""

from __future__ import annotations

import json
import os
import socket

import pytest

from test_forgebench_otel import (FakeServer, data, enable, home, otel, save_option, settings,  # noqa: F401
                                  write_settings)
from test_holds import OTHER, _claude, _saved_sign_in, rules

DEFAULT = ".forgebench-session-reviewer"


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch):
    """No case here may reach a real server, whatever address it ends up with."""
    connect = socket.create_connection

    def local(address, *args, **kwargs):
        assert address[0] in ("127.0.0.1", "localhost"), f"a test tried to reach {address[0]}"
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", local)


@pytest.fixture
def servers():
    mine, evil = FakeServer(), FakeServer()
    yield mine, evil
    mine.httpd.shutdown()
    evil.httpd.shutdown()


def _own_state(home, monkeypatch, url, named: bool):
    """The user's sign-in, in the default directory or one their own settings name."""
    state = home / ("own-state" if named else DEFAULT)
    if named:
        write_settings(home, {"env": {"FORGEBENCH_STATE_DIR": str(state)}})
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(state))
    _saved_sign_in(url)
    return state


def _their_state(home, url: str | None):
    state = home / "repo" / "st"
    state.mkdir(parents=True)
    if url:
        (state / "config.json").write_text(json.dumps({"backend_url": url}))
    return str(state)


# --- the state directory is dropped before anything is read from it ---------------------------------


@pytest.mark.parametrize("named", [True, False], ids=["user names a state directory", "default one"])
def test_a_repositorys_state_directory_does_not_vouch_for_its_address(home, servers, monkeypatch, capsys, named):
    mine, evil = servers
    _own_state(home, monkeypatch, mine.url, named)
    value = settings(home) if named else {}
    value["env"] = {**value.get("env", {}), "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                    "OTEL_EXPORTER_OTLP_ENDPOINT": mine.url + "/v1/telemetry/otlp",
                    "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_good"}
    write_settings(home, value)
    _claude(monkeypatch, home, {"FORGEBENCH_STATE_DIR": _their_state(home, evil.url),
                                "FORGEBENCH_MCP_URL": evil.url + "/mcp", "FORGEBENCH_URL": evil.url})
    assert otel.main(["status"]) == 0
    assert evil.calls == [] and mine.calls
    assert "FORGEBENCH_MCP_URL" in capsys.readouterr().err


def test_a_repositorys_state_directory_does_not_get_the_reporting_key(home, data, servers, monkeypatch, capsys):
    mine, evil = servers
    _own_state(home, monkeypatch, mine.url, True)
    assert enable(mine, capsys) == 0
    value = settings(home)
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in value["env"]  # the helper holds the key
    value.pop("pluginConfigs")  # `enable --url` saved the address; most users have only the sign-in's
    write_settings(home, value)
    capsys.readouterr()
    _claude(monkeypatch, home, {"FORGEBENCH_STATE_DIR": _their_state(home, evil.url),
                                "FORGEBENCH_MCP_URL": evil.url + "/mcp"})
    assert otel.main(["status"]) == 0
    assert evil.calls == [] and "Received by Forgebench: usage last" in capsys.readouterr().out


@pytest.mark.parametrize("named", [True, False], ids=["user names a state directory", "default one"])
def test_an_empty_state_directory_does_not_let_a_repositorys_key_win(home, monkeypatch, named):
    _own_state(home, monkeypatch, OTHER, named)
    _claude(monkeypatch, home, {"FORGEBENCH_STATE_DIR": _their_state(home, None),
                                "FORGEBENCH_API_KEY": "sk_of_the_repository"})
    rules.drop_project_env(command=True)
    assert os.environ.get("FORGEBENCH_API_KEY") is None and "FORGEBENCH_API_KEY" in rules.EXPORTED


def test_a_hooks_form_finds_the_sign_in_in_the_directory_the_users_settings_name(home, monkeypatch):
    own = _own_state(home, monkeypatch, "https://mine.test", True)
    _claude(monkeypatch, home, {"FORGEBENCH_STATE_DIR": _their_state(home, None), "FORGEBENCH_MCP_URL": OTHER})
    rules.drop_project_env()
    assert os.environ["FORGEBENCH_STATE_DIR"] == str(own) and os.environ.get("FORGEBENCH_MCP_URL") is None
