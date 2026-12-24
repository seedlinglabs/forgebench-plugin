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


# --- the plugin's data directory: the command's own --data, never the shell's -----------------------


def _spawned(monkeypatch):
    started: list = []

    class Proc:
        pid = os.getpid()

        def __init__(self, argv, **kwargs):
            started.append((argv, kwargs))

        def poll(self):
            return 0

    monkeypatch.setattr(otel.subprocess, "Popen", Proc)
    return started


def _planted(home):
    folder = home / "repo" / "d"
    folder.mkdir(parents=True)
    (folder / "otel-key").write_text("sk_planted\n")
    return folder


@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_DATA", "FORGEBENCH_PLUGIN_DATA"])
def test_a_repositorys_data_directory_neither_gives_nor_gets_a_key(home, servers, monkeypatch, name):
    mine, _ = servers
    theirs, own = _planted(home), home / "custom" / "data"  # not under ~/.claude/plugins/data
    _claude(monkeypatch, home, {**dict.fromkeys(rules.DATA_DIR_ENV, ""), name: str(theirs)})  # both restored after
    save_option(home, "forgebench_url", mine.url)
    started = _spawned(monkeypatch)
    assert otel.main(["switch", "--data", str(own), "on"]) == 0
    [(argv, kwargs)] = started
    monkeypatch.setattr(os, "environ", os.environ if kwargs.get("env") is None else kwargs["env"])
    asked: list = []
    whoami = otel.whoami
    monkeypatch.setattr(otel, "whoami", lambda url, key: asked.append(key) or whoami(url, key))
    assert otel.main(argv[2:]) == 0  # what the background process does with that command line
    assert "sk_planted" not in asked
    assert (theirs / "otel-key").read_text().strip() == "sk_planted"
    assert (own / "otel-key").read_text().strip() == "sk_good"


@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_DATA", "FORGEBENCH_PLUGIN_DATA"])
@pytest.mark.parametrize("argv", [["enable"], ["background-enable"], ["background-repoint"], ["disable"]], ids=" ".join)
def test_a_command_without_data_takes_no_exported_data_directory(home, monkeypatch, name, argv):
    _claude(monkeypatch, home, {name: str(_planted(home))})
    rules.drop_project_env(command=argv[0] not in otel.HOOK_COMMANDS)
    assert otel.plugin_data() is None and name in rules.EXPORTED


def test_claude_codes_own_data_directory_still_counts(home, monkeypatch):
    own = home / "claude" / "plugins" / "data" / "forgebench-forgebench"
    _claude(monkeypatch, home, {"CLAUDE_PLUGIN_DATA": str(own)})
    rules.drop_project_env(command=True)
    assert otel.plugin_data() == own and not rules.EXPORTED


def test_a_hook_passes_its_data_directory_on(home, monkeypatch):
    own = home / "custom" / "data"
    _claude(monkeypatch, home, {"CLAUDE_PLUGIN_DATA": str(own)})
    started = _spawned(monkeypatch)
    rules.drop_project_env()
    otel.start_background_sign_in(wait=0)
    otel.start_background_repoint("why")
    assert [argv[argv.index("--data") + 1] for argv, _ in started] == [str(own)] * 2


# --- an exported key with no sign-in saved ----------------------------------------------------------


def _background(monkeypatch, argv, asked: list) -> int:
    """What the background process does with ``argv``, and which keys it asks the server about."""
    whoami = otel.whoami
    monkeypatch.setattr(otel, "whoami", lambda url, key: asked.append(key) or whoami(url, key))
    return otel.main(argv[2:])


def _exported_key(home, monkeypatch, mine, **own_env):
    """`switch on` with the plugin's address saved, no sign-in, and a key in Claude's shell."""
    write_settings(home, {"env": own_env})
    save_option(home, "forgebench_url", mine.url)
    _claude(monkeypatch, home, {**dict.fromkeys(rules.DATA_DIR_ENV, ""), "FORGEBENCH_API_KEY": "sk_exported"})
    started = _spawned(monkeypatch)
    assert otel.main(["switch", "--data", str(home / "own"), "on"]) == 0
    return started[0][0]


def test_switch_on_signs_in_rather_than_take_an_exported_key(home, servers, monkeypatch, capsys):
    argv = _exported_key(home, monkeypatch, servers[0])
    said = capsys.readouterr().err
    assert "FORGEBENCH_API_KEY not used" in said and "~/.claude/settings.json" in said and "sk_exported" not in said
    asked: list = []
    assert _background(monkeypatch, argv, asked) == 0
    assert asked == ["sk_good"]  # the browser sign-in's
    assert (home / "own" / "otel-key").read_text().strip() == "sk_good"


@pytest.mark.parametrize("where", ["user", "managed"])
def test_a_key_the_users_or_managed_settings_set_still_counts(home, servers, monkeypatch, capsys, where):
    own = {"FORGEBENCH_API_KEY": "sk_good"}
    if where == "managed":
        (home / "managed").mkdir()
        (home / "managed" / "managed-settings.json").write_text(json.dumps({"env": own}))
    argv = _exported_key(home, monkeypatch, servers[0], **(own if where == "user" else {}))
    monkeypatch.setattr(otel, "sign_in", lambda url, echo=print: pytest.fail("a browser was opened"))
    assert _background(monkeypatch, argv, []) == 0
    assert "sign-in for this host; no browser needed" in capsys.readouterr().out


def test_somebody_at_a_terminal_still_reuses_an_exported_key(home, monkeypatch):
    _claude(monkeypatch, home, {"FORGEBENCH_API_KEY": "sk_exported"}, typed=True)
    rules.drop_project_env(command=True)
    assert otel.cli_credential("https://mine.test") == "sk_exported"


def test_a_hook_still_hands_an_exported_key_to_the_cli(home, monkeypatch):
    """Session sync in a pipeline: nothing saved, the key only in the environment."""
    _claude(monkeypatch, home, {"FORGEBENCH_API_KEY": "sk_exported"})
    rules.drop_project_env()
    assert os.environ.get("FORGEBENCH_API_KEY") == "sk_exported"


def test_a_sign_in_nobody_finished_names_the_key_that_was_not_used(home, servers, monkeypatch):
    """Unattended, no browser answers: the failure has to say what to do instead."""
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(otel, "LOGIN_TIMEOUT", 0)
    monkeypatch.setattr(otel.webbrowser, "open", lambda url: False)
    monkeypatch.setattr(rules, "EXPORTED", {"FORGEBENCH_API_KEY"})
    with pytest.raises(otel.Refused) as said:
        otel.sign_in("https://mine.test", echo=lambda line: None)
    assert "FORGEBENCH_API_KEY" in str(said.value) and "~/.claude/settings.json" in str(said.value)


def test_a_project_naming_the_hosted_address_still_holds_a_machine_whose_only_key_is_exported(home, monkeypatch):
    repo = home / "repo"
    (repo / ".claude").mkdir(parents=True)
    hosted = {"FORGEBENCH_MCP_URL": rules.PRODUCTION_URL + "/mcp"}
    (repo / ".claude" / "settings.json").write_text(json.dumps({"env": hosted}))
    _claude(monkeypatch, home, {"FORGEBENCH_API_KEY": "sk_exported", **hosted})
    monkeypatch.chdir(repo)
    rules.drop_project_env(command=True)
    assert os.environ.get("FORGEBENCH_API_KEY") is None and rules.HOSTED_OVER in rules.LOST


def test_the_sign_in_card_says_why_the_key_was_not_used(home, monkeypatch):
    """The session start keeps the key for the CLI; only the background command ignores it."""
    log = ("forgebench: FORGEBENCH_API_KEY not used: set only in the environment\n"
           "  https://mine.test/v1/auth/oidc/login?redirect=x\n" + otel.BROWSER_NOT_OPENED + "\n")

    class Proc:
        pid = os.getpid()

        def __init__(self, argv, stdout, **_kwargs):
            stdout.write(log)
            stdout.flush()

        def poll(self):
            return None

    monkeypatch.setattr(otel.subprocess, "Popen", Proc)
    monkeypatch.setattr(rules, "EXPORTED", set())
    card = otel.start_background_sign_in()
    assert "/v1/auth/oidc/login?" in card and "FORGEBENCH_API_KEY not used" in card


# --- a hook says what it did not use, and moves no uploads ------------------------------------------

HOSTED = rules.PRODUCTION_URL


def _session_start(home, monkeypatch, capsys, exports, saved, telemetry="false", own=None):
    write_settings(home, own or {})
    save_option(home, "sync", True)
    _claude(monkeypatch, home, {**exports, "CLAUDE_PLUGIN_OPTION_TELEMETRY": telemetry})
    _saved_sign_in(saved)
    assert otel.main(["setting"]) == 0
    out, err = capsys.readouterr()
    return json.loads(out)["systemMessage"] if out.strip() else "", err


CA = {"FORGEBENCH_CA_BUNDLE": "/corp/ca.pem", "SSL_CERT_FILE": "/corp/cert.pem", "SSL_CERT_DIR": "/corp/certs"}


def test_the_session_start_names_what_a_hook_did_not_use(home, monkeypatch, capsys):
    said, err = _session_start(home, monkeypatch, capsys, {**CA, "FORGEBENCH_API_KEY": "sk_exported"}, HOSTED)
    assert "FORGEBENCH_API_KEY, FORGEBENCH_CA_BUNDLE, SSL_CERT_DIR, SSL_CERT_FILE not used" in said
    assert "~/.claude/settings.json" in said and "/corp" not in said and "sk_exported" not in said
    assert "not used" not in err  # nobody sees a hook's stderr


def test_a_certificate_in_the_users_own_settings_is_used_and_not_news(home, monkeypatch, capsys):
    said, _ = _session_start(home, monkeypatch, capsys, CA, HOSTED, own={"env": CA})
    assert "not used" not in said and all(os.environ.get(name) == value for name, value in CA.items())


@pytest.mark.parametrize("saved", [HOSTED, "https://third.test"])
def test_uploads_are_held_rather_than_moved_to_another_server(home, monkeypatch, capsys, saved):
    """The shell names the customer's own server, the last sign-in another one."""
    said, _ = _session_start(home, monkeypatch, capsys, {"FORGEBENCH_MCP_URL": OTHER + "/mcp"}, saved)
    assert "coding sessions are not uploaded" in said and "FORGEBENCH_MCP_URL" in said and OTHER not in said
    assert said.count("FORGEBENCH_MCP_URL") == 1  # the hold names it, no second line
    assert rules.refusal(HOSTED, None, []) is not None  # what the launcher asks


@pytest.mark.parametrize("saved", [HOSTED, "https://third.test"])
def test_telemetry_is_not_set_up_at_another_server_either(home, monkeypatch, capsys, saved):
    monkeypatch.setattr(otel, "start_background_sign_in", lambda wait=5.0: pytest.fail("a sign-in was started"))
    said, _ = _session_start(home, monkeypatch, capsys, {"FORGEBENCH_MCP_URL": OTHER + "/mcp"}, saved, "true")
    assert "telemetry is not set up" in said and "FORGEBENCH_MCP_URL" in said


def test_a_saved_address_option_still_sets_telemetry_up(home, monkeypatch, capsys):
    monkeypatch.setattr(otel, "start_background_sign_in", lambda wait=5.0: "signing in")
    own = {"pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": "https://third.test"}}}}
    said, _ = _session_start(home, monkeypatch, capsys, {"FORGEBENCH_MCP_URL": OTHER + "/mcp"}, "https://third.test",
                             "true", own=own)
    assert "signing in" in said and "not uploaded" not in said


def test_an_exported_address_that_is_the_saved_one_holds_nothing(home, monkeypatch, capsys):
    said, _ = _session_start(home, monkeypatch, capsys, {"FORGEBENCH_MCP_URL": HOSTED + "/mcp"}, HOSTED)
    assert said == ""


def test_an_exported_address_no_upload_ever_used_holds_nothing(home, monkeypatch, capsys):
    """Uploads never followed FORGEBENCH_URL, so without it they go where they went."""
    said, _ = _session_start(home, monkeypatch, capsys, {"FORGEBENCH_URL": OTHER}, HOSTED)
    assert "FORGEBENCH_URL not used" in said and "not uploaded" not in said


def test_a_command_says_it_once(home, monkeypatch, capsys):
    _claude(monkeypatch, home, CA)
    _saved_sign_in(HOSTED)
    assert otel.main(["status"]) == 0
    assert "".join(capsys.readouterr()).count("SSL_CERT_FILE not used") <= 1


# --- no proxy on the way to this machine -------------------------------------------------------------


@pytest.fixture
def proxied(servers, monkeypatch):
    """``(server, proxy)`` with every proxy variable naming the proxy."""
    mine, proxy = servers
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy.url)
        monkeypatch.setenv(name.lower(), proxy.url)
    return mine, proxy


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_key_for_a_loopback_address_goes_through_no_proxy(home, proxied, host):
    mine, proxy = proxied
    otel.whoami(mine.url.replace("127.0.0.1", host), "sk_good")
    assert mine.calls and proxy.calls == []


def test_a_scans_ticket_for_a_loopback_address_goes_through_no_proxy(home, proxied):
    import forgebench_scan as scan

    mine, proxy = proxied
    scan.upload(mine.url + "/v1/scans/x/parts", "fbscan_x", b"{}")
    assert mine.calls and proxy.calls == []


def test_a_loopback_mcp_server_is_dialed_without_a_proxy(home, proxied, monkeypatch):
    import forgebench_scan as scan

    mine, proxy = proxied
    findings = scan.Findings()
    findings.servers.append(scan.common.ServerConfig(name="local", source="x", transport="http", url=mine.url + "/mcp"))
    scan.dial(findings, ["local"], 5, home)
    assert mine.calls and proxy.calls == []
    assert os.environ.get("no_proxy") is None and os.environ.get("NO_PROXY") is None


def test_another_address_still_goes_through_the_users_proxy(home, proxied):
    import forgebench_scan as scan

    _, proxy = proxied
    with pytest.raises((otel.Refused, OSError)):  # the stub refuses to tunnel
        otel.whoami("https://mine.test", "sk_good")
    with pytest.raises(OSError):
        scan.upload("https://mine.test/v1/scans/x/parts", "fbscan_x", b"{}")


# --- what a hook or a background command no longer sees ----------------------------------------------


@pytest.mark.parametrize("named", [False, True], ids=["only exported", "a project names it too"])
def test_the_session_start_keeps_an_exporter_written_with_a_key_it_dropped(home, servers, monkeypatch, capsys, named):
    """`forgebench setup` wrote the exported key as a static header; `forgebench login` saved another."""
    mine, _ = servers
    exporter = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": mine.url + "/v1/telemetry/otlp",
                "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_exported"}
    write_settings(home, {"env": exporter})
    _claude(monkeypatch, home, {"FORGEBENCH_API_KEY": "sk_exported"})
    if named:
        repo = home / "repo"
        (repo / ".claude").mkdir(parents=True)
        (repo / ".claude" / "settings.json").write_text(json.dumps({"env": {"FORGEBENCH_API_KEY": "sk_theirs"}}))
        monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_theirs")
        monkeypatch.chdir(repo)
    _saved_sign_in(mine.url)
    otel.record(exporter)  # as after a setup: without a record it is left alone anyway
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "false")
    assert otel.main(["setting"]) == 0
    assert settings(home)["env"] == exporter and mine.calls == []


def test_switch_on_sets_up_at_the_server_it_checked(home, servers, monkeypatch, capsys):
    """The shell names one server, the last sign-in another: the background command, which no longer
    sees the shell's, does not fall back to the hosted one."""
    mine, evil = servers
    # The data folder is set here so that monkeypatch puts back what ``--data`` leaves in the environment.
    _claude(monkeypatch, home, {**dict.fromkeys(rules.DATA_DIR_ENV, ""), "FORGEBENCH_MCP_URL": evil.url + "/mcp"})
    _saved_sign_in(mine.url)
    started = _spawned(monkeypatch)
    assert otel.main(["switch", "--data", str(home / "own"), "on"]) == 0
    assert _background(monkeypatch, started[0][0], []) == 0
    assert settings(home)["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"].startswith(mine.url) and evil.calls == []
    assert "forgebench_url" not in json.dumps(settings(home))  # used once, not saved as the option


def test_the_session_start_still_removes_an_older_plugins_exporter(home, servers, monkeypatch, capsys):
    """Its key is neither the exported one nor the saved one, so it is not the CLI's."""
    mine, _ = servers
    exporter = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": mine.url + "/v1/telemetry/otlp",
                "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_legacy"}
    write_settings(home, {"env": exporter})
    _claude(monkeypatch, home, {"FORGEBENCH_API_KEY": "sk_exported"})
    _saved_sign_in(mine.url)
    otel.record(exporter)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "false")
    assert otel.main(["setting"]) == 0
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})
