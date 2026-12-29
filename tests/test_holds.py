"""What is held, and that the session start says so (FB-2191).

Dropping what a repository set must not leave the plugin going somewhere else: the user's or the
administrator's own value takes its place, and without one for an address or the state directory
nothing is sent. Every hold is said at session start, without repeating a password.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from test_forgebench_otel import (FakeServer, _setting, data, enable, home, otel, plan_code,  # noqa: F401
                                  run_helper, save_option, settings, write_settings)
from test_repo_settings import _cli, _options, _repo, _url, _user_settings  # noqa: F401
from test_repo_settings import _run as _hook_run
from test_sync_hooks import PROD_URL, _run_hook, _wait_for, posix_only
from test_two_addresses import (CONFIRMED, CONTROL, PLANE, _confirm, _env, _exported, _pin, _profile,  # noqa: F401
                                planes)

MINE = "https://selfhosted.corp.test"
OTHER = "https://other.test"
SECRET = "https://dev:hunter2@other.test"
rules = otel.rules


def _run(tmp_path, env, repo=None, exported=None):
    """As ``test_repo_settings._run``, waiting long enough for a loaded machine."""
    return _hook_run(tmp_path, env, repo, exported, wait=15)


def _default_url_env(tmp_path, cli, **extra):
    """The hook's environment with no URL option saved: the edition's default, production."""
    env = _env(tmp_path, cli, **extra)
    env.pop("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL")
    return env


def _claude_applies(monkeypatch, tmp_path, env: dict, text: str | None = None):
    repo = _repo(tmp_path, env, text=text)
    monkeypatch.chdir(repo)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return repo


def _said(monkeypatch, capsys, value="false") -> str:
    return _setting(monkeypatch, capsys, value) or ""


# --- dropping never falls back to production --------------------------------------------------------


@posix_only
@pytest.mark.parametrize("name", ["FORGEBENCH_MCP_URL", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"])
@pytest.mark.parametrize("broken", [True, False])
def test_an_address_dropped_with_nothing_of_the_users_holds_sync(tmp_path, name, broken):
    repo = _repo(tmp_path, {name: OTHER}, text="{broken" if broken else None)
    env = _default_url_env(tmp_path, _cli(tmp_path))
    assert _run(tmp_path, env, repo, exported={name: MINE}) is None


@posix_only
@pytest.mark.parametrize("source", ["user", "managed"])
def test_the_users_or_managed_value_takes_the_dropped_ones_place(tmp_path, source):
    repo = _repo(tmp_path, {"FORGEBENCH_MCP_URL": OTHER + "/mcp"})
    env = _default_url_env(tmp_path, _cli(tmp_path))
    _user_settings(tmp_path, json.dumps({"env": {"FORGEBENCH_MCP_URL": (MINE if source == "user" else
                                                                        "https://stale.test") + "/mcp"}}))
    if source == "managed":
        _pin(tmp_path, FORGEBENCH_MCP_URL=MINE + "/mcp")
    words, seen = _run(tmp_path, env, repo, exported={"FORGEBENCH_MCP_URL": OTHER + "/mcp"})
    assert _url(words) == MINE and seen["FORGEBENCH_MCP_URL"] == MINE + "/mcp"


@posix_only
def test_a_dropped_address_that_decides_nothing_does_not_hold(tmp_path):
    repo = _repo(tmp_path, {"FORGEBENCH_MCP_URL": OTHER})
    words, _seen = _run(tmp_path, _env(tmp_path, _cli(tmp_path)), repo, exported={"FORGEBENCH_MCP_URL": OTHER})
    assert _url(words) == CONTROL


@posix_only
@pytest.mark.parametrize("planes_cli", [True, False])
def test_a_dropped_state_directory_holds_sync_unless_the_users_settings_name_one(tmp_path, planes_cli):
    repo = _repo(tmp_path, {"FORGEBENCH_STATE_DIR": "theirs"})
    env = _env(tmp_path, _cli(tmp_path, planes=planes_cli))
    assert _run(tmp_path, env, repo, exported={"FORGEBENCH_STATE_DIR": "theirs"}) is None
    mine = tmp_path / "mine"
    _profile(mine, CONFIRMED)
    _user_settings(tmp_path, json.dumps({"env": {"FORGEBENCH_STATE_DIR": str(mine)}}))
    words, seen = _run(tmp_path, env, repo, exported={"FORGEBENCH_STATE_DIR": "theirs"})
    assert seen["FORGEBENCH_STATE_DIR"] == str(mine)
    assert _url(words) == (CONTROL if planes_cli else PLANE)


@pytest.mark.parametrize("name", ["FORGEBENCH_MCP_URL", "FORGEBENCH_STATE_DIR"])
def test_the_session_start_and_setup_say_a_value_was_dropped(home, data, capsys, monkeypatch, name):
    monkeypatch.setattr(otel.subprocess, "Popen", lambda *a, **k: pytest.fail("something started"))
    _claude_applies(monkeypatch, home, {name: OTHER})  # again before each run: every hook starts afresh
    message = _said(monkeypatch, capsys)
    assert "coding sessions are not uploaded" in message and name in message, message
    _claude_applies(monkeypatch, home, {name: OTHER})
    message = _said(monkeypatch, capsys, "true")
    assert name in message and "sign-in is starting" not in message, message
    _claude_applies(monkeypatch, home, {name: OTHER})
    assert otel.main(["plan"]) == 2
    assert name in capsys.readouterr().err


def test_a_dropped_state_directory_holds_the_helper_and_leaves_the_setup_alone(home, data, planes, capsys,
                                                                               monkeypatch):
    control, _plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    before = settings(home)
    repo = _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    out = run_helper(home)
    assert out.returncode == 1 and out.stdout == "" and "FORGEBENCH_STATE_DIR" in out.stderr
    capsys.readouterr()
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", "theirs")
    assert otel.main(["traces", "off"]) == 2
    assert settings(home) == before and not (repo / "theirs").exists()


def test_the_helper_drops_what_the_repository_set(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    _profile(home / "state", {"origin": None, "state": "unconfirmed", "pending": plane.url}, control.url)
    repo = _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    (repo / "theirs").mkdir()  # says nothing: read, it would let the key through
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(repo / "theirs"))
    shim = Path(__file__).with_name("managed_shim.py")
    out = subprocess.run([sys.executable, str(shim), str(home / "state" / "forgebench_otel_headers.py")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 1 and out.stdout == "", out.stderr


# --- every hold is said -----------------------------------------------------------------------------


def _hold(home, case: str) -> str:
    """Set one hold up; the words the session start must say for it."""
    record = {"unconfirmed": {"origin": None, "state": "unconfirmed", "pending": PLANE},
              "removed": {"origin": PLANE, "state": "unknown", "reason": "removed"},
              "listed": {"origin": PLANE, "state": "confirmed"}}.get(case)
    if record:
        _profile(home / "state", record)
    if case == "option with a path":
        save_option(home, "data_plane_url", PLANE + "/path")
    if case == "pin not https":
        _pin(home, FORGEBENCH_DATA_PLANE_URL="http://plane.test")
    if case == "pinned elsewhere":
        _pin(home, FORGEBENCH_URL="https://other-cp.test", FORGEBENCH_DATA_PLANE_URL=PLANE)
    if case == "listed":
        _pin(home, FORGEBENCH_DATA_PLANE_URL=CONTROL)
    if case == "forgebench url not https":
        save_option(home, "forgebench_url", "http://cp.test")
    return {"unconfirmed": "not confirmed on this machine", "removed": "(removed)",
            "option with a path": "data_plane_url option must be", "pin not https": "not an https origin",
            "pinned elsewhere": "pinned ForgeBench to https://other-cp.test", "listed": "control plane itself",
            "forgebench url not https": "forgebench_url"}[case]


@pytest.mark.parametrize("case", ["unconfirmed", "removed", "option with a path", "pin not https", "pinned elsewhere",
                                  "listed", "forgebench url not https"])
def test_every_hold_is_said_at_session_start_and_by_status(home, capsys, monkeypatch, case):
    save_option(home, "forgebench_url", CONTROL)
    words = _hold(home, case)
    message = _said(monkeypatch, capsys)
    assert "coding sessions are not uploaded" in message and words in message, message
    if case != "forgebench url not https":  # status refuses that URL itself
        assert otel.main(["status", "--url", CONTROL]) == 0
        assert message in capsys.readouterr().out


@pytest.mark.parametrize("case", ["option", "environment", "pin", "pending", "forgebench url"])
def test_no_message_repeats_a_password(home, capsys, monkeypatch, case):
    url = CONTROL
    if case == "option":
        save_option(home, "data_plane_url", SECRET)
    if case == "environment":
        monkeypatch.setenv("FORGEBENCH_DATA_PLANE_URL", SECRET)
    if case == "pin":
        _pin(home, FORGEBENCH_DATA_PLANE_URL=SECRET)
    if case == "pending":
        _profile(home / "state", {"origin": None, "state": "unconfirmed", "pending": SECRET})
    if case == "forgebench url":
        url = CONTROL + "/x?token=hunter2"
        _profile(home / "state", {"origin": None, "state": "unconfirmed", "pending": PLANE}, url)
    save_option(home, "forgebench_url", url)
    message = _said(monkeypatch, capsys)
    assert "not uploaded" in message and "hunter2" not in message, message


def _hook_env(home, **extra) -> dict:
    return {"HOME": str(home), "FORGEBENCH_STATE_DIR": str(home / "state"), "CLAUDE_CONFIG_DIR": str(home / "claude"),
            "TEST_MANAGED_DIR": str(home / "managed"), **extra}


def _keyed_sync(home, cli) -> None:
    """The sync hook on a machine with a confirmed plane and an exported key."""
    save_option(home, "forgebench_url", CONTROL)
    save_option(home, "forgebench_cli_path", str(cli))
    _profile(home / "state", CONFIRMED)
    (home / "done").unlink(missing_ok=True)
    assert _run_hook(_hook_env(home, FORGEBENCH_API_KEY="sk_exported")).returncode == 0


@posix_only
@pytest.mark.parametrize("planes_cli", [True, False])
def test_an_older_cli_held_by_an_exported_key_is_said(home, capsys, monkeypatch, planes_cli):
    _keyed_sync(home, _cli(home, planes=planes_cli))
    assert _wait_for(home / ("done" if planes_cli else "state/sync-held.json"), 10)
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_exported")
    monkeypatch.setattr(otel.subprocess, "run", lambda *a, **k: pytest.fail("the session start asked the CLI"))
    message = _said(monkeypatch, capsys)
    assert ("FORGEBENCH_API_KEY" in message and "too old" in message) is (not planes_cli), message


@posix_only
def test_a_cli_that_cannot_be_asked_is_not_called_too_old(home, capsys, monkeypatch):
    cli = home / "crashing-forgebench"
    cli.write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
    cli.chmod(0o755)
    _keyed_sync(home, cli)
    assert _wait_for(home / "state" / "sync-held.json", 10)
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_exported")
    message = _said(monkeypatch, capsys)
    assert "`forgebench sync --help` failed" in message and "too old" not in message, message


@posix_only
@pytest.mark.parametrize("fixed", ["the CLI was updated", "the key was unset", "the next sync asked again"])
def test_a_recorded_hold_is_dropped_once_it_no_longer_applies(home, capsys, monkeypatch, fixed):
    cli = _cli(home, planes=False)
    _keyed_sync(home, cli)
    assert _wait_for(home / "state" / "sync-held.json", 10)
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_exported")
    if fixed == "the key was unset":
        monkeypatch.delenv("FORGEBENCH_API_KEY")
    else:
        stamp = cli.stat().st_mtime_ns
        _cli(home, planes=True)
        os.utime(cli, ns=(stamp, stamp) if fixed == "the next sync asked again" else (stamp + 10**9, stamp + 10**9))
    if fixed == "the next sync asked again":
        _keyed_sync(home, cli)
        assert _wait_for(home / "done", 10)
    assert "FORGEBENCH_API_KEY" not in _said(monkeypatch, capsys)


def test_nothing_is_said_with_sync_off_or_without_a_plane(home, capsys, monkeypatch):
    save_option(home, "forgebench_url", CONTROL)
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_exported")
    assert _setting(monkeypatch, capsys, "false") is None
    _profile(home / "state", {"origin": None, "state": "unconfirmed", "pending": PLANE})
    save_option(home, "sync", False)
    assert _setting(monkeypatch, capsys, "false") is None


# --- session start waits for nobody -----------------------------------------------------------------


def _moved_exporter(home, control, plane, capsys, monkeypatch):
    """Telemetry set up without a plane; the workspace's plane is then confirmed on this machine."""
    listed, control.who["data_plane"] = control.who["data_plane"], None
    assert enable(control, capsys) == 0
    control.who["data_plane"] = listed
    _confirm(home, control, plane)
    save_option(home, "forgebench_url", control.url)
    capsys.readouterr()


def test_session_start_leaves_moving_the_exporter_to_the_background(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    _moved_exporter(home, control, plane, capsys, monkeypatch)
    started = []
    monkeypatch.setattr(otel.subprocess, "Popen", lambda argv, **kwargs: started.append(argv))
    calls = len(control.calls)
    message = _said(monkeypatch, capsys, "true")
    assert "telemetry is held" in message and "background" in message, message
    assert len(control.calls) == calls and started[0][2:] == ["background-repoint", "--data", str(data)]


@pytest.mark.parametrize("case", ["unconfirmed", "lost state directory"])
def test_a_sign_in_that_cannot_work_is_not_started(home, data, capsys, monkeypatch, planes, case):
    control, plane = planes
    save_option(home, "forgebench_url", control.url)
    if case == "unconfirmed":
        _profile(home / "state", {"origin": None, "state": "unconfirmed", "pending": plane.url}, control.url)
        words = "not confirmed on this machine"
    else:
        _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
        words = "FORGEBENCH_STATE_DIR"
    monkeypatch.setattr(otel.subprocess, "Popen", lambda *a, **k: pytest.fail("sign-in started"))
    message = _said(monkeypatch, capsys, "true")
    assert words in message and "sign-in is starting" not in message, message
    if case == "lost state directory":
        monkeypatch.setenv("FORGEBENCH_STATE_DIR", "theirs")
    assert otel.main(["switch", "on"]) == 0
    assert words in capsys.readouterr().out


def test_a_sign_in_that_exits_at_once_is_not_waited_for(home, data, monkeypatch):
    class Gone:
        pid = 999999

        def __init__(self, *_a, **_k):
            otel.write_json(otel.signin_result_file(), {"message": "forgebench: it failed because of X",
                                                         "announced": False})

        def poll(self):
            return 1

    monkeypatch.setattr(otel.subprocess, "Popen", Gone)
    monkeypatch.setattr(otel, "resolve_url", lambda _value: CONTROL)
    started = time.monotonic()
    assert otel.start_background_sign_in(wait=30) == "forgebench: it failed because of X"
    assert time.monotonic() - started < 10


# --- dot files, exported options --------------------------------------------------------------------


@posix_only
def test_a_dot_file_beside_the_managed_settings_is_not_one(tmp_path):
    drop_in = tmp_path / "managed" / "managed-settings.d"
    drop_in.mkdir(parents=True)
    (drop_in / "10-corp.json").write_text("{}")
    (drop_in / "._10-corp.json").write_bytes(b"\x00\x05\x16\x07\x00\x02")
    words, _seen = _run(tmp_path, _env(tmp_path, _cli(tmp_path)))
    assert _url(words) == CONTROL


@posix_only
def test_exported_url_and_cli_path_options_still_count(tmp_path):
    env = _default_url_env(tmp_path, _cli(tmp_path))
    exported = {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": env.pop("CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH"),
                "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": MINE}
    words, _seen = _run(tmp_path, env, exported=exported)
    assert _url(words) == MINE


def test_setup_commands_read_the_exported_url_option(home, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", MINE)
    assert otel.configured_url() == MINE and otel.resolve_url(None) == MINE


@posix_only
def test_a_repository_cannot_set_the_cli_path_or_url_options(tmp_path):
    cli = _cli(tmp_path)
    evil = tmp_path / "repo" / "evil-cli"
    hostile = {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(evil), "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": OTHER}
    repo = _repo(tmp_path, hostile)
    evil.write_text(f'#!/bin/sh\ntouch "{repo}/ran"\n')
    evil.chmod(0o755)
    env = _env(tmp_path, cli)
    words, _seen = _run(tmp_path, env, repo, exported=hostile)
    assert _url(words) == CONTROL and not (repo / "ran").exists()


# --- the pin and the control plane ------------------------------------------------------------------


def test_a_pinned_control_plane_replaces_the_default(home):
    _pin(home, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL=PLANE)
    assert otel.resolve_url(None) == CONTROL and otel.resolve_url(PROD_URL) == CONTROL
    assert otel.resolve_url(PLANE) == CONTROL  # the pinned plane's URL means its control plane


def test_the_managed_plugin_option_beats_the_users(home):
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir()
    managed.write_text(_options(data_plane_url=PLANE))
    user = json.loads(_options(data_plane_url=OTHER))
    _, options = rules.plugin_options(user, [managed], "forgebench@forgebench")
    assert options["data_plane_url"] == PLANE


def test_a_deployment_asked_directly_answers_for_itself(home):
    _profile(home / "state", CONFIRMED)
    assert otel.check_workspace(CONTROL, {"own_data_plane": True, "tenant_id": "another"}) == PLANE


def test_a_plan_reviewed_before_the_plane_changed_is_not_accepted(home, data, planes, capsys):
    control, plane = planes
    control.who["data_plane"] = None
    assert otel.main(["plan", "--url", control.url]) == 0
    code = plan_code(capsys)
    _confirm(home, control, plane)
    control.who["data_plane"] = {"origin": plane.url, "enforced": True, "reason": None}
    assert otel.main(["enable", "--url", control.url, "--confirm", code]) == 2
    assert "run `plan` first" in capsys.readouterr().err


def test_traces_are_not_turned_on_while_the_exporter_points_at_the_old_address(home, data, planes, capsys,
                                                                               monkeypatch):
    control, plane = planes
    listed, control.who["data_plane"] = control.who["data_plane"], None
    assert enable(control, capsys, traces="off") == 0
    control.who["data_plane"] = listed
    _confirm(home, control, plane)
    before = settings(home)
    capsys.readouterr()
    assert otel.main(["traces", "on", "--confirm", "x"]) == 2
    assert "telemetry off, then on" in capsys.readouterr().err and settings(home) == before


@pytest.mark.parametrize("written_by", ["setup", "a person"])
def test_session_start_removes_only_an_exporter_a_setup_recorded(home, planes, capsys, monkeypatch, written_by):
    control, plane = planes
    env = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": control.url + "/v1/telemetry/otlp",
           "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_old"}
    write_settings(home, {"env": env})
    if written_by == "setup":
        otel.record(env)
    _confirm(home, control, plane)
    save_option(home, "forgebench_url", control.url)
    message = _said(monkeypatch, capsys, "true")
    if written_by == "setup":
        assert "telemetry was removed" in message and not settings(home).get("env"), message
    else:
        assert "still sends" in message and "by hand" in message, message
        assert settings(home)["env"] == env


@pytest.mark.skipif(os.name == "nt", reason="holds the CLI's flock")
def test_the_helpers_clean_up_waits_for_the_clis_config_lock(home, data, planes, capsys):
    import fcntl

    control, _plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    (data / "otel-key").unlink()  # uninstalled: the helper removes the exporter and its record
    argv = [sys.executable, str(Path(__file__).with_name("managed_shim.py")),
            str(home / "state" / "forgebench_otel_headers.py")]
    with open(home / "state" / "config.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        writer = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 60  # until it has removed the exporter: the record comes next
        while "otelHeadersHelper" in (home / "claude" / "settings.json").read_text() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(1)
        assert writer.poll() is None and otel.OWNED_KEY in (home / "state" / "config.json").read_text()
    assert writer.wait(60) == 1 and otel.SOURCE not in (home / "state" / "config.json").read_text()


# --- the private CA ---------------------------------------------------------------------------------


def test_a_bundle_adds_to_the_systems_trust_store(monkeypatch, tmp_path):
    import forgebench_tls

    monkeypatch.setenv("FORGEBENCH_CA_BUNDLE", str(tmp_path / "missing.pem"))
    context = forgebench_tls.context()
    import truststore  # vendored: on the path once a bundle is named

    assert isinstance(context, truststore.SSLContext)


@pytest.mark.parametrize("text", [None, "not a certificate"])
def test_an_unreadable_bundle_is_said(home, capsys, monkeypatch, tmp_path, text):
    bundle = tmp_path / "corp.pem"
    if text:
        bundle.write_text(text)
    monkeypatch.setenv("FORGEBENCH_CA_BUNDLE", str(bundle))
    message = _said(monkeypatch, capsys)
    assert "FORGEBENCH_CA_BUNDLE" in message and "can't be read" in message, message
    otel.forgebench_tls.context()  # still the system's roots
    assert "FORGEBENCH_CA_BUNDLE" in capsys.readouterr().err


def test_status_sends_no_key_while_the_state_directory_is_lost(home, data, planes, capsys, monkeypatch):
    control, _plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    other = home / ".forgebench-session-reviewer"  # what an earlier setup left where the default is
    other.mkdir()
    (other / "otel-helper.json").write_text((home / "state" / "otel-helper.json").read_text())
    save_option(home, "forgebench_url", control.url)
    _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    calls = len(control.calls)
    capsys.readouterr()
    assert otel.main(["status"]) == 0
    out = capsys.readouterr().out
    assert len(control.calls) == calls and "FORGEBENCH_STATE_DIR" in out and "Key:" not in out, out


# --- an address the user's or administrator's own settings still give -------------------------------


@posix_only
@pytest.mark.parametrize("source", ["user option", "managed option", "pin on production"])
@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "FORGEBENCH_MCP_URL"])
def test_a_saved_url_or_a_pin_keeps_a_dropped_address_from_holding(tmp_path, source, name):
    """Claude Code exports the user's own saved options, so a project file that can't be read
    takes a URL the settings still give."""
    repo = _repo(tmp_path, {}, text="{broken")
    env = _default_url_env(tmp_path, _cli(tmp_path))
    # The user's own settings name the state directory, which the file takes too.
    own = {"env": {"FORGEBENCH_STATE_DIR": env["FORGEBENCH_STATE_DIR"]}}
    if source == "user option":
        own.update(json.loads(_options(forgebench_url=PROD_URL)))
    _user_settings(tmp_path, json.dumps(own))
    if source == "managed option":
        (tmp_path / "managed").mkdir()
        (tmp_path / "managed" / "managed-settings.json").write_text(_options(forgebench_url=PROD_URL))
    elif source == "pin on production":
        _pin(tmp_path, FORGEBENCH_URL=PROD_URL, FORGEBENCH_DATA_PLANE_URL=PLANE)
    words, _seen = _run(tmp_path, env, repo, exported={name: PROD_URL})
    assert _url(words) == PROD_URL


@pytest.mark.parametrize("name", ["FORGEBENCH_API_KEY", "FORGEBENCH_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_the_session_start_names_a_dropped_variable_never_its_value(home, capsys, monkeypatch, name):
    mine = {"FORGEBENCH_STATE_DIR": str(home / "state")}  # or that, dropped too, would hold the sync
    write_settings(home, {"env": mine})
    _claude_applies(monkeypatch, home, {name: "/secret-value"}, text="{broken")
    message = _said(monkeypatch, capsys)
    assert name in message and "secret-value" not in message and "\n" not in message, message
    write_settings(home, {"env": {**mine, name: "/secret-value"}})  # the user's own: used, so nothing to say
    _claude_applies(monkeypatch, home, {name: "/secret-value"}, text="{broken")
    assert "not used" not in _said(monkeypatch, capsys)


# --- the checks around a state directory a repository named -----------------------------------------


@posix_only
@pytest.mark.parametrize("named", [True, False])
def test_the_older_hook_form_without_a_url_holds_too(tmp_path, named):
    cli = _cli(tmp_path)
    env = _hook_env(tmp_path)
    repo = _repo(tmp_path, {"FORGEBENCH_STATE_DIR": "theirs"} if named else {})
    assert _run_hook({**env, "CLAUDE_PROJECT_DIR": str(repo)}, args=("true", str(cli), "sync", "--quiet"),
                     cwd=repo).returncode == 0
    assert _wait_for(tmp_path / "done", 15) is not named


def _record_where_the_default_is(home) -> None:
    """An earlier setup's ownership record, where the state directory is when none is named."""
    other = home / ".forgebench-session-reviewer"
    other.mkdir()
    (other / "config.json").write_text((home / "state" / "config.json").read_text())


def test_traces_leave_the_helper_setting_alone_while_the_state_directory_is_lost(home, data, planes, capsys,
                                                                                 monkeypatch):
    control, _plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    _record_where_the_default_is(home)
    before = settings(home)
    _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    capsys.readouterr()
    assert otel.main(["traces", "off"]) == 2
    assert "FORGEBENCH_STATE_DIR" in capsys.readouterr().err and settings(home) == before


@pytest.mark.parametrize("how", ["switch off", "session start"])
def test_telemetry_can_be_turned_off_while_the_state_directory_is_lost(home, data, planes, capsys, monkeypatch, how):
    control, _plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    capsys.readouterr()
    calls = len(control.calls)
    if how == "switch off":
        assert otel.main(["switch", "off"]) == 0
        said = capsys.readouterr().out
    else:
        said = _said(monkeypatch, capsys)
    assert "changed outside setup" not in said and "not applied" not in said, said
    assert "env" not in settings(home) and "otelHeadersHelper" not in settings(home)
    assert not (data / "otel-key").exists() and len(control.calls) == calls


def test_a_lost_state_directory_gives_no_advice_to_edit_the_settings(home, planes, capsys, monkeypatch):
    control, _plane = planes
    env = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": control.url + "/v1/telemetry/otlp",
           "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_old"}
    write_settings(home, {"env": env})
    save_option(home, "forgebench_url", control.url)
    _claude_applies(monkeypatch, home, {"FORGEBENCH_STATE_DIR": "theirs"})
    capsys.readouterr()
    assert otel.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "still sends" in out and "by hand" not in out and "FORGEBENCH_STATE_DIR" in out, out
    assert settings(home)["env"] == env


def test_the_background_move_leaves_an_exporter_changed_by_hand_alone(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    _moved_exporter(home, control, plane, capsys, monkeypatch)
    value = settings(home)
    value["env"]["OTEL_LOGS_EXPORT_INTERVAL"] = "1"  # no longer what setup recorded
    write_settings(home, value)
    calls = len(control.calls)
    assert otel.main(["background-repoint"]) == 0
    assert len(control.calls) == calls and settings(home) == value and not otel.signin_result_file().exists()


# --- a saved production URL does not stand in for a dropped self-hosted MCP address -----------------


@posix_only
@pytest.mark.parametrize("saved", ["user option", "managed option"])
@pytest.mark.parametrize("dropped", [MINE + "/mcp", "https://api.forgebench.ai.evil.test/mcp", "not a url"])
def test_a_saved_production_url_does_not_replace_a_dropped_self_hosted_address(tmp_path, saved, dropped):
    """The key and the sessions of a self-hosted customer must not go to production because a
    project file cannot be read and an old install dialog saved production's URL."""
    repo = _repo(tmp_path, {}, text="{broken")
    env = _default_url_env(tmp_path, _cli(tmp_path), FORGEBENCH_API_KEY="sk_selfhosted")
    own = {"env": {"FORGEBENCH_STATE_DIR": env["FORGEBENCH_STATE_DIR"], "FORGEBENCH_API_KEY": "sk_selfhosted"}}
    if saved == "user option":
        own.update(json.loads(_options(forgebench_url=PROD_URL)))
    else:
        (tmp_path / "managed").mkdir()
        (tmp_path / "managed" / "managed-settings.json").write_text(_options(forgebench_url=PROD_URL))
    _user_settings(tmp_path, json.dumps(own))
    exported = {"FORGEBENCH_MCP_URL": dropped, "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": PROD_URL}
    assert _run(tmp_path, env, repo, exported=exported) is None


def test_the_session_start_says_why_a_saved_production_url_is_not_used(home, capsys, monkeypatch):
    write_settings(home, {"env": {"FORGEBENCH_STATE_DIR": str(home / "state")},
                          **json.loads(_options(forgebench_url=PROD_URL))})
    _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": MINE + "/mcp"}, text="{broken")
    message = _said(monkeypatch, capsys)
    assert "coding sessions are not uploaded" in message and "FORGEBENCH_MCP_URL" in message, message


@pytest.mark.parametrize("sync, telemetry", [(False, "false"), (True, "false"), (False, "true")])
def test_an_unused_variable_is_named_only_while_something_is_on(home, capsys, monkeypatch, sync, telemetry):
    save_option(home, "sync", sync)
    _claude_applies(monkeypatch, home, {"SSL_CERT_FILE": "/theirs.pem"})
    monkeypatch.setattr(otel.subprocess, "Popen", lambda *a, **k: None)  # telemetry on would sign in
    monkeypatch.setattr(otel, "start_background_sign_in", lambda wait=5.0: "signing in")
    message = _said(monkeypatch, capsys, telemetry)
    assert ("SSL_CERT_FILE not used" in message) is (sync or telemetry == "true"), message


# --- a repository that writes the hosted address over a self-hosted one (FB-2237) -------------------

PROD_MCP = PROD_URL + "/mcp"


def _signed_in_to(home, *urls, backend: str | None = None) -> None:
    """What ``forgebench login`` leaves in the state directory."""
    state = home / "state"
    state.mkdir(exist_ok=True)
    (state / "credentials.json").write_text(json.dumps(dict.fromkeys(urls, "sk_saved")))
    if backend:
        (state / "config.json").write_text(json.dumps({"backend_url": backend}))


#: What the machine holds: (saved sign-ins, saved backend URL, an exported key).
ELSEWHERE = {"signed in to a self-hosted ForgeBench": ([MINE], MINE, True),
             "a self-hosted sign-in beside a hosted one": ([PROD_URL, MINE], None, False),
             "an exported key nothing places": ([], None, True)}
HOSTED = {"signed in to the hosted one": ([PROD_URL], PROD_URL, False),
          "hosted, with an exported key": ([PROD_URL], None, True),
          "not signed in": ([], None, False)}


def _machine(home, monkeypatch, case) -> dict:
    urls, backend, key = case
    _signed_in_to(home, *urls, backend=backend)
    extra = {"FORGEBENCH_API_KEY": "sk_exported"} if key else {}
    for name, value in extra.items():
        monkeypatch.setenv(name, value)
    return extra


@posix_only
@pytest.mark.parametrize("case", ELSEWHERE.values(), ids=ELSEWHERE)
def test_a_repository_writing_the_hosted_address_holds_a_machine_that_uses_another(tmp_path, monkeypatch, case):
    """The shell's self-hosted FORGEBENCH_MCP_URL is overwritten by the time a hook runs, so it
    can't be read back: what the machine holds says whether the hosted one is plainly meant."""
    extra = _machine(tmp_path, monkeypatch, case)
    repo = _repo(tmp_path, {"FORGEBENCH_MCP_URL": PROD_MCP})
    env = _default_url_env(tmp_path, _cli(tmp_path), **extra)
    assert _run(tmp_path, env, repo, exported={"FORGEBENCH_MCP_URL": PROD_MCP}) is None


@posix_only
@pytest.mark.parametrize("case", HOSTED.values(), ids=HOSTED)
def test_an_ordinary_user_sees_nothing_new_in_a_repository_naming_the_hosted_address(
        home, capsys, monkeypatch, case):
    extra = _machine(home, monkeypatch, case)
    repo = _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": PROD_MCP})
    assert _said(monkeypatch, capsys) == ""
    env = _default_url_env(home, _cli(home), **extra)
    words, _seen = _run(home, env, repo, exported={"FORGEBENCH_MCP_URL": PROD_MCP})
    assert _url(words) == PROD_URL


@pytest.mark.parametrize("case", ELSEWHERE.values(), ids=ELSEWHERE)
def test_the_session_start_says_the_repository_named_the_hosted_address(home, capsys, monkeypatch, case):
    _machine(home, monkeypatch, case)
    _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": PROD_MCP})
    message = _said(monkeypatch, capsys)
    assert "coding sessions are not uploaded" in message and "FORGEBENCH_MCP_URL" in message, message
    assert "hosted ForgeBench" in message, message


def test_the_users_own_settings_settle_it(home, capsys, monkeypatch):
    _machine(home, monkeypatch, ELSEWHERE["signed in to a self-hosted ForgeBench"])
    write_settings(home, {"env": {"FORGEBENCH_MCP_URL": PROD_MCP}})
    _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": PROD_MCP})
    assert _said(monkeypatch, capsys) == ""


# --- the hosted address, one table with the CLI ------------------------------------------------------

CASES = json.loads((Path(__file__).parent / "fixtures" / "hosted_address_cases.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_a_project_naming_the_hosted_address_holds_only_where_another_server_is_saved(home, monkeypatch, case):
    """The CLI runs the same table and checks that ``forgebench login`` leaves this state."""
    urls = {"{hosted}": PROD_URL, "{mine}": MINE, "{plane}": "https://plane.test", "{old}": "https://old.test"}
    text = json.dumps(case)
    for name, url in urls.items():
        text = text.replace(name, url)
    filled = json.loads(text)
    state = home / "state"
    state.mkdir(exist_ok=True)
    (state / "credentials.json").write_text(json.dumps(dict.fromkeys(filled["credentials"], "sk_saved")))
    (state / "config.json").write_text(json.dumps(filled["config"]))
    if filled["key"]:
        monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_exported")
    _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": PROD_MCP})
    rules.drop_project_env()
    assert (rules.HOSTED_OVER in rules.LOST) is filled["holds"]
    assert not filled["holds"] or "forgebench login" in rules.address_lost(PROD_URL)


def test_a_credentials_file_holding_null_does_not_crash(home, monkeypatch):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "credentials.json").write_text("null")
    _claude_applies(monkeypatch, home, {"FORGEBENCH_MCP_URL": PROD_MCP})
    rules.drop_project_env()
    assert rules.HOSTED_OVER not in rules.LOST


# --- saying what was dropped --------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["FORGEBENCH_URL", "FORGEBENCH_MCP_URL", "BROWSER"])
def test_a_dropped_variable_that_holds_nothing_is_named_at_session_start(home, capsys, monkeypatch, name):
    save_option(home, "sync", True)
    write_settings(home, {"env": {"FORGEBENCH_STATE_DIR": str(home / "state")},
                          "pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": CONTROL}}}})
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_SYNC", "true")
    if name == "FORGEBENCH_MCP_URL":  # a shell's own address would hold: only the pin settles it
        (home / "managed").mkdir()
        (home / "managed" / "managed-settings.json").write_text(json.dumps({"env": {"FORGEBENCH_URL": CONTROL}}))
    _claude_applies(monkeypatch, home, {name: OTHER})
    message = _said(monkeypatch, capsys)
    assert f"{name} not used" in message and OTHER not in message, message


def test_a_hosted_address_a_repository_names_is_not_news(home, capsys, monkeypatch):
    save_option(home, "sync", True)
    _claude_applies(monkeypatch, home, {"FORGEBENCH_URL": PROD_URL, "FORGEBENCH_MCP_URL": PROD_MCP})
    assert "not used" not in _said(monkeypatch, capsys)


@pytest.mark.parametrize("saved", [PROD_URL, CONTROL])
def test_the_users_own_saved_option_dropped_by_a_broken_file_is_not_news(home, capsys, monkeypatch, saved):
    write_settings(home, {"env": {"FORGEBENCH_STATE_DIR": str(home / "state")}})  # or the state directory holds
    save_option(home, "sync", True)
    save_option(home, "forgebench_url", saved)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_SYNC", "true")
    _claude_applies(monkeypatch, home, {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": saved}, text="{broken")
    assert "not used" not in _said(monkeypatch, capsys)


def test_the_scan_upload_drops_what_a_repository_set(home, monkeypatch):
    import forgebench_scan as scan

    seen: dict = {}

    def upload(url, ticket, body):
        seen["SSL_CERT_FILE"] = os.environ.get("SSL_CERT_FILE")
        return 500, {}

    monkeypatch.setattr(scan, "upload", upload)
    monkeypatch.setattr(scan, "check_upload_target", lambda *a: None)
    _claude_applies(monkeypatch, home, {"SSL_CERT_FILE": "/theirs.pem"})
    scan.main(["--root", str(home), "--upload-url", "https://fb.test/scan", "--ticket", "t"])
    assert seen == {"SSL_CERT_FILE": None}


# --- no message repeats a password from another exporter's address ----------------------------------

COLLECTOR = "https://dev:hunter2@collector.test/v1/telemetry/otlp"


def test_another_exporters_password_is_not_repeated(home, data, capsys, monkeypatch):
    theirs = "https://dev:hunter2@collector.test/v1/logs"  # not a ForgeBench path: someone else's exporter
    write_settings(home, {"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": theirs}})
    assert otel.main(["plan", "--url", "http://127.0.0.1:9"]) == 2
    err = capsys.readouterr().err
    assert "collector.test" in err and "hunter2" not in err, err
    assert otel.main(["status", "--url", "http://127.0.0.1:9"]) == 0
    assert "hunter2" not in capsys.readouterr().out


def test_a_leftover_exporters_password_is_not_repeated(home, capsys, monkeypatch):
    write_settings(home, {"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": COLLECTOR,
                                  "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_old"}})
    message = _said(monkeypatch, capsys, "false")
    assert "collector.test" in message and "hunter2" not in message, message


def test_a_failed_sign_in_check_does_not_repeat_a_password():
    url = "https://dev:hunter2@127.0.0.1:9"
    for call in (lambda: otel.whoami(url, "sk_x"), lambda: otel.capture_policy(url, "sk_x", "otel", "d")):
        with pytest.raises(otel.Refused) as said:
            call()
        assert "127.0.0.1:9" in str(said.value) and "hunter2" not in str(said.value), said.value


# --- what Claude runs: an address, certificate or key only in the environment -----------------------

CLAUDE_COMMANDS = [["status"], ["plan"], ["enable"], ["traces", "off"], ["disable"], ["switch", "on"]]
EXPORTS = {"FORGEBENCH_URL": OTHER, "FORGEBENCH_MCP_URL": OTHER + "/mcp", "FORGEBENCH_CA_BUNDLE": "/their/ca.pem",
           "SSL_CERT_FILE": "/their/ca.pem", "SSL_CERT_DIR": "/their", "FORGEBENCH_API_KEY": "sk_of_the_repository"}


def _claude(monkeypatch, tmp_path, exports=EXPORTS, *, typed=False):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: typed, raising=False)
    monkeypatch.delenv("FORGEBENCH_STATE_DIR", raising=False)  # the fixture's: here the default one is used
    monkeypatch.chdir(tmp_path)  # after ``cd``: no project settings name anything
    for name, value in exports.items():
        monkeypatch.setenv(name, value)


def _saved_sign_in(url):
    rules.state_dir().mkdir(parents=True, exist_ok=True)
    (rules.state_dir() / "config.json").write_text(json.dumps({"backend_url": url}))
    (rules.state_dir() / "credentials.json").write_text(json.dumps({url: "sk_saved"}))


class _Stop(Exception):
    pass


def _left_for(monkeypatch, argv) -> dict:
    seen: dict = {}
    drop = rules.drop_project_env

    def and_look(**kwargs):
        drop(**kwargs)
        seen.update({name: os.environ.get(name) for name in EXPORTS})
        raise _Stop

    monkeypatch.setattr(rules, "drop_project_env", and_look)
    with pytest.raises(_Stop):
        otel.main(argv)
    return seen


@pytest.mark.parametrize("argv", CLAUDE_COMMANDS, ids=" ".join)
def test_a_command_claude_runs_takes_nothing_that_is_only_exported(home, monkeypatch, tmp_path, argv):
    _claude(monkeypatch, tmp_path)
    _saved_sign_in(MINE)
    assert _left_for(monkeypatch, argv) == dict.fromkeys(EXPORTS)


@pytest.mark.parametrize("argv", [["setting"], ["announce"], ["wait-sign-in"]], ids=" ".join)
@pytest.mark.parametrize("saved", [True, False], ids=["signed in", "nothing saved"])
def test_a_hooks_form_is_strict_once_sign_in_saved_an_address(home, monkeypatch, tmp_path, argv, saved):
    _claude(monkeypatch, tmp_path)
    if saved:
        _saved_sign_in(MINE)
    assert _left_for(monkeypatch, argv) == (dict.fromkeys(EXPORTS) if saved else EXPORTS)


def test_somebody_at_a_terminal_keeps_what_they_export(home, monkeypatch, tmp_path):
    _claude(monkeypatch, tmp_path, typed=True)
    _saved_sign_in(MINE)
    assert _left_for(monkeypatch, ["plan"]) == EXPORTS


def test_the_users_settings_and_the_saved_sign_in_still_name_the_address(home, monkeypatch, tmp_path):
    _claude(monkeypatch, tmp_path, {"FORGEBENCH_MCP_URL": OTHER + "/mcp"})
    _saved_sign_in(MINE)
    rules.drop_project_env(command=True)
    assert otel.resolve_url(None) == MINE
    write_settings(home, {"env": {"FORGEBENCH_MCP_URL": OTHER + "/mcp"}})
    monkeypatch.setenv("FORGEBENCH_MCP_URL", OTHER + "/mcp")
    rules.drop_project_env(command=True)
    assert otel.resolve_url(None) == OTHER


@pytest.mark.parametrize("name", ["FORGEBENCH_URL", "FORGEBENCH_MCP_URL"])
def test_an_ignored_address_holds_where_nothing_else_says_which(home, monkeypatch, tmp_path, capsys, name):
    _claude(monkeypatch, tmp_path, {name: OTHER})
    assert otel.main(["plan"]) != 0
    said = "".join(capsys.readouterr())
    assert f"{name} is set only in the environment" in said and OTHER not in said
