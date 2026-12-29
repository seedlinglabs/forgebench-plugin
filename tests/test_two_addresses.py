"""A workspace with its own deployment has two addresses (FB-2191): sign-in and settings stay on the
control plane, session sync and telemetry go to the data plane, and unknown means hold.

The saved profile is the forgebench CLI's ``config.json`` ``data_planes`` entry; the plugin only reads it.
Both "addresses" here are fake loopback servers, so every request each one received can be listed.
"""

from __future__ import annotations

import json
import os
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from test_forgebench_otel import (FakeServer, _setting, data as data, enable, home as home, otel, run_helper, save_option,
                                  settings, write_settings)
from test_sync_hooks import PROD_URL, _run_hook, _wait_for, posix_only

PLANE = "https://plane.corp.test"
CONTROL = "https://cp.test"


# --- the launcher ----------------------------------------------------------------------------------


def _cli(tmp_path, *, planes: bool):
    """A CLI that records every call. ``planes``: whether its ``sync --help`` lists --data-plane-url."""
    flag = "  --data-plane-url URL" if planes else ""
    script = tmp_path / "fake-forgebench"
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$*" = "sync --help" ]; then
            echo help >> "{tmp_path}/helped"
            echo "usage: forgebench sync [--url URL]{flag}"
            exit 0
        fi
        printf '%s\\n' "$*" > "{tmp_path}/argv"
        printf '%s' "${{FORGEBENCH_DATA_PLANE_URL-}}" > "{tmp_path}/plane"
        cat > /dev/null
        touch "{tmp_path}/done"
        """))
    script.chmod(0o755)
    return script


def _env(tmp_path, cli, **extra):
    return {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(cli), "HOME": str(tmp_path),
            "FORGEBENCH_STATE_DIR": str(tmp_path / "state"),
            "TEST_MANAGED_DIR": str(tmp_path / "managed"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
            "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": CONTROL, **extra}


def _profile(state_dir, record, control=CONTROL):
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "config.json"  # the CLI's one settings file: keep what else it holds
    saved = json.loads(path.read_text()) if path.exists() else {}
    path.write_text(json.dumps({**saved, "data_planes": {control: record}}))


def _pin(tmp_path, **env):
    (tmp_path / "managed").mkdir(exist_ok=True)
    (tmp_path / "managed" / "managed-settings.json").write_text(json.dumps({"env": env}))


def _sync(tmp_path, env):
    """``(--url, --data-plane-url)`` the CLI was given, or None when it was not started."""
    assert _run_hook(env).returncode == 0
    if not _wait_for(tmp_path / "done", 5):
        return None
    time.sleep(0.05)
    words = (tmp_path / "argv").read_text().strip().split()
    plane = words[words.index("--data-plane-url") + 1] if "--data-plane-url" in words else ""
    return words[words.index("--url") + 1], plane


CONFIRMED = {"origin": PLANE, "state": "confirmed", "tenant_id": "t-1"}
HELD = [{"origin": None, "state": "unconfirmed", "pending": PLANE},
        {"origin": PLANE, "state": "unknown", "reason": "removed"},
        {"origin": None, "state": "unknown", "reason": "lookup"},
        {"origin": PLANE, "state": "unknown", "reason": "tenant"},
        {"origin": PLANE, "state": "something-new"}]


@posix_only
@pytest.mark.parametrize("planes", [True, False])
@pytest.mark.parametrize("record", [None, {"origin": None, "state": "none", "previous": [PLANE]}])
def test_without_a_plane_the_cli_is_called_exactly_as_before(tmp_path, planes, record):
    if record:
        _profile(tmp_path / "state", record)
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=planes))) == (CONTROL, "")
    assert not (tmp_path / "helped").exists()  # not even a second CLI call


@posix_only
def test_the_plane_option_reaches_a_current_cli_with_the_control_url(tmp_path):
    env = _env(tmp_path, _cli(tmp_path, planes=True), CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL=PLANE)
    assert _sync(tmp_path, env) == (CONTROL, PLANE)


@posix_only
def test_the_plane_option_saved_by_a_rollout_kit_is_read(tmp_path):
    _pin(tmp_path)
    (tmp_path / "managed" / "managed-settings.json").write_text(json.dumps(
        {"pluginConfigs": {"forgebench@forgebench": {"options": {"data_plane_url": PLANE}}}}))
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=True))) == (CONTROL, PLANE)


@pytest.mark.parametrize("reverse", [False, True])
def test_routes_only_use_options_from_the_same_installation(home, monkeypatch, reverse):
    foreign = "https://foreign-plane.test"
    configs = [
        ("forgebench@forgebench", {"options": {"sync": True, "forgebench_url": CONTROL}}),
        ("forgebench@forgebench-dev", {"options": {"sync": False, "data_plane_url": foreign}}),
    ]
    doc = {"pluginConfigs": dict(reversed(configs) if reverse else configs)}
    write_settings(home, doc)
    _profile(home / "state", CONFIRMED)
    monkeypatch.setattr(otel.launcher, "knows_planes", lambda _: True)
    args = ["sync", "--url", CONTROL]
    assert otel.launcher.route(args, "/synthetic-cli") == args
    assert otel.resolve_url(None) == CONTROL
    assert otel.data_address(CONTROL) == (PLANE, "saved")
    exporter = {**doc, "env": {"OTEL_EXPORTER_OTLP_ENDPOINT": PLANE + otel.OTEL_SUFFIX}}
    assert otel.rules.hold_reason(exporter, CONTROL) is not None  # legacy helper has no owner


def test_saved_sync_off_is_not_overridden_by_the_hook_environment(home, monkeypatch):
    write_settings(home, {"pluginConfigs": {"forgebench@forgebench": {"options": {"sync": False}}}})
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_SYNC", "true")
    assert otel.launcher.option("sync") == "false"
    monkeypatch.setattr(otel.launcher, "detach", lambda: pytest.fail("disabled sync detached"))
    assert otel.launcher.main(["sync", "--quiet"]) == 0
    assert otel.launcher.main(["true", "/synthetic-cli", "sync", "--url", CONTROL]) == 0


def test_ambiguous_installation_holds_sync_and_telemetry(home, capsys):
    write_settings(home, {"pluginConfigs": {
        "forgebench@corp-one": {"options": {"forgebench_url": CONTROL}},
        "forgebench@corp-two": {"options": {"data_plane_url": PLANE}},
    }})
    assert otel.launcher.route(["sync", "--url", CONTROL], "/synthetic-cli") is None
    assert otel.main(["plan"]) == 2
    assert "ambiguous" in capsys.readouterr().err


def test_renamed_installation_reads_the_same_entry_in_managed_and_user_settings(home, monkeypatch):
    entry = "forgebench@corp-market"
    monkeypatch.setattr(otel.launcher, "install_marketplace", lambda: "corp-market")
    monkeypatch.setattr(otel, "install_marketplace", lambda: "corp-market")
    monkeypatch.setattr(otel.launcher, "knows_planes", lambda _: True)
    write_settings(home, {"pluginConfigs": {entry: {"options": {"forgebench_url": CONTROL}},
                                          "forgebench@forgebench": {"options": {"sync": False}}}})
    path = home / "managed" / "managed-settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"pluginConfigs": {
        "forgebench@forgebench": {"options": {"data_plane_url": "https://foreign.test"}},
        entry: {"options": {"data_plane_url": PLANE}},
    }}))
    args = ["sync", "--url", CONTROL]
    assert otel.launcher.option("sync") == "true"
    assert otel.launcher.route(args, "/synthetic-cli") == [*args, "--data-plane-url", PLANE]
    assert otel.launcher.route(["sync"], "/synthetic-cli") == [*args, "--data-plane-url", PLANE]
    assert otel.launcher.route([*args, "--data-plane-url", "https://unscoped.test"], "/synthetic-cli") is None
    assert otel.data_address(CONTROL) == (PLANE, "option")
    assert otel.launcher.route(["sync", "--url", "https://another-control.test"], "/synthetic-cli") is None


def test_cli_environment_credential_is_held_for_the_wrong_installation(home, monkeypatch):
    foreign = "https://other-control.test"
    write_settings(home, {"pluginConfigs": {
        "forgebench@forgebench": {"options": {"forgebench_url": CONTROL}},
        "forgebench@forgebench-dev": {"options": {"forgebench_url": foreign}},
    }})
    state = home / "state"
    state.mkdir(exist_ok=True)
    (state / "credentials.json").write_text(json.dumps({CONTROL: "synthetic-own", foreign: "synthetic-foreign"}))
    monkeypatch.setenv("FORGEBENCH_API_KEY", "synthetic-foreign")
    args = ["sync", "--url", CONTROL]
    assert otel.launcher.route(args, "/synthetic-cli") is None
    assert otel.cli_credential(CONTROL) == "synthetic-own"
    monkeypatch.setenv("FORGEBENCH_API_KEY", "synthetic-own")
    assert otel.launcher.route(args, "/synthetic-cli") == args
    monkeypatch.delenv("FORGEBENCH_API_KEY")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", foreign)
    assert otel.launcher.route(["sync", "--url", foreign], "/synthetic-cli") is None
    with pytest.raises(otel.Refused, match="different ForgeBench plugin installation"):
        otel.resolve_url(None)


@pytest.mark.parametrize("reverse", [False, True])
def test_headers_helper_uses_its_recorded_installation(home, data, planes, capsys, monkeypatch, reverse):
    control, plane = planes
    _confirm(home, control, plane)
    assert enable(control, capsys) == 0
    doc = settings(home)
    configs = [
        ("forgebench@forgebench", {"options": {"forgebench_url": control.url, "data_plane_url": plane.url}}),
        ("forgebench@forgebench-dev", {"options": {"telemetry": False, "data_plane_url": "https://foreign.test"}}),
    ]
    doc["pluginConfigs"] = dict(reversed(configs) if reverse else configs)
    write_settings(home, doc)
    assert run_helper(home).returncode == 0
    monkeypatch.setattr(otel, "install_marketplace", lambda: "forgebench-dev")
    assert otel.current_key(doc) is None
    assert otel.main(["status", "--url", "https://foreign.test"]) == 0
    assert not any("/usage/telemetry/status" in path for _, path, _ in control.calls)


@posix_only
@pytest.mark.parametrize("how", ["option", "profile", "pin"])
def test_an_older_cli_is_sent_to_the_plane_never_the_control_plane(tmp_path, how):
    extra = {"FORGEBENCH_MCP_URL": "https://mcp.corp.test/mcp"}
    if how == "option":
        extra["CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL"] = PLANE
    elif how == "profile":
        _profile(tmp_path / "state", CONFIRMED)
    else:
        _pin(tmp_path, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL=PLANE)
    sent = _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=False), **extra))
    assert sent is not None and sent[0] == PLANE


@posix_only
def test_with_a_plane_the_pinned_control_plane_beats_the_mcp_derived_one(tmp_path):
    _pin(tmp_path, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL=PLANE)
    env = _env(tmp_path, _cli(tmp_path, planes=True), CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL=PROD_URL,
               FORGEBENCH_MCP_URL="https://mcp.corp.test/mcp")
    assert _sync(tmp_path, env)[0] == CONTROL


@posix_only
@pytest.mark.parametrize("record", HELD)
def test_an_older_cli_is_not_started_while_the_plane_is_held(tmp_path, record):
    _profile(tmp_path / "state", record)
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=False))) is None
    assert (tmp_path / "helped").exists()


@posix_only
@pytest.mark.parametrize("record", HELD)
def test_a_current_cli_applies_the_hold_itself(tmp_path, record):
    _profile(tmp_path / "state", record)
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=True))) == (CONTROL, "")


@posix_only
@pytest.mark.parametrize("extra,pin", [
    ({"FORGEBENCH_API_KEY": "sk_of_who_knows", "CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL": PLANE}, None),
    ({"CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL": "https://other.test"}, PLANE),
    ({"CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL": "http://plane.corp.test"}, None),
])
def test_an_older_cli_is_not_started_when_the_address_or_key_cannot_be_trusted(tmp_path, extra, pin):
    if pin:
        _pin(tmp_path, FORGEBENCH_DATA_PLANE_URL=pin)
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=False), **extra)) is None


# --- telemetry -------------------------------------------------------------------------------------


@pytest.fixture
def planes(home, monkeypatch):
    """A control plane that lists a second server as the workspace's data plane."""
    for name in ("FORGEBENCH_DATA_PLANE_URL", "FORGEBENCH_URL", "CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL"):
        monkeypatch.delenv(name, raising=False)
    control, plane = FakeServer(), FakeServer()
    control.who = {"tenant_id": "t-1", "own_data_plane": False,
                   "data_plane": {"origin": plane.url, "enforced": True, "reason": None}}
    yield control, plane
    control.httpd.shutdown()
    plane.httpd.shutdown()


def _confirm(home, control, plane, **extra):
    _profile(home / "state", {"origin": plane.url, "state": "confirmed", "tenant_id": "t-1", **extra}, control.url)


def _exported(home):
    return settings(home).get("env", {}).get("OTEL_EXPORTER_OTLP_ENDPOINT")


@pytest.mark.parametrize("how", ["profile", "option"])
def test_telemetry_goes_to_the_plane_and_everything_else_stays_on_the_control_plane(
        home, data, planes, capsys, monkeypatch, how):
    control, plane = planes
    if how == "profile":
        _confirm(home, control, plane)
    else:
        save_option(home, "data_plane_url", plane.url)
    assert enable(control, capsys) == 0
    assert _exported(home) == plane.url + "/v1/telemetry/otlp"
    assert any(p.startswith("/v1/sessions/capture-policy") for _, p, _ in control.calls)
    assert plane.calls == []  # setup sends the plane nothing
    assert json.loads((home / "state" / "otel-helper.json").read_text())["control"] == control.url


def test_plan_names_both_addresses(home, data, planes, capsys):
    control, plane = planes
    _confirm(home, control, plane)
    assert otel.main(["plan", "--url", control.url]) == 0
    out = capsys.readouterr().out
    assert f"Telemetry goes to {plane.url}/v1/telemetry/otlp" in out
    assert f"Sign-in and settings stay with {control.url}" in out


def _nothing_written(home):
    assert not (home / "claude" / "settings.json").exists() or "env" not in settings(home)
    assert not (home / "state" / "otel-helper.json").exists()


@pytest.mark.parametrize("case", ["no local address", "lookup failed", "address missing", "another workspace",
                                  "address changed", "plane gone"])
def test_enable_holds_when_the_address_is_unknown(home, data, planes, capsys, case):
    control, plane = planes
    if case == "lookup failed":
        del control.who["data_plane"]
    elif case == "address missing":
        control.who["data_plane"] = {"origin": None, "enforced": True, "reason": "address_missing"}
        _confirm(home, control, plane)
    elif case == "another workspace":
        control.who["tenant_id"] = "t-2"
        _confirm(home, control, plane)
    elif case == "address changed":
        control.who["data_plane"]["origin"] = "https://moved.corp.test"
        _confirm(home, control, plane)
    elif case == "plane gone":
        control.who["data_plane"] = None
        _confirm(home, control, plane)
    assert enable(control, capsys) == 2
    assert "nothing was" in capsys.readouterr().err.lower()
    _nothing_written(home)
    assert not any(m == "PATCH" for m, _, _ in control.calls) and plane.calls == []


@pytest.mark.parametrize("record", HELD)
def test_plan_holds_with_a_held_profile(home, data, planes, capsys, record):
    control, plane = planes
    _profile(home / "state", record, control.url)
    assert otel.main(["plan", "--url", control.url]) == 2
    assert control.calls == [] and plane.calls == []


def test_the_administrators_pin_beats_the_option(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    (home / "managed").mkdir()
    (home / "managed" / "managed-settings.json").write_text(
        json.dumps({"env": {"FORGEBENCH_DATA_PLANE_URL": plane.url}}))
    save_option(home, "data_plane_url", "https://other.test")
    assert otel.main(["plan", "--url", control.url]) == 2
    assert "administrator pinned" in capsys.readouterr().err


def test_a_workspace_without_a_plane_records_the_sign_in_and_makes_the_same_requests(home, data, capsys, planes):
    control, other = planes
    control.who = {"tenant_id": "t-1", "own_data_plane": False, "data_plane": None}
    assert enable(control, capsys) == 0
    assert _exported(home) == control.url + "/v1/telemetry/otlp"
    helper = json.loads((home / "state" / "otel-helper.json").read_text())
    assert helper["control"] == helper["endpoint"] == control.url
    assert helper["plugin_entry"] == "forgebench@forgebench"
    assert set(json.loads((home / "state" / "otel-status.json").read_text())) == {"workspace"}
    assert [(m, p.split("?")[0]) for m, p, _ in control.calls] == [
        ("GET", "/v1/auth/whoami"), ("GET", "/v1/sessions/capture-policy"), ("GET", "/v1/sessions/capture-policy"),
        ("PATCH", "/v1/sessions/capture-policy"), ("POST", "/v1/sessions/capture-policy/ack")]
    assert run_helper(home).returncode == 0


def test_the_helper_stops_the_key_when_the_workspace_moves_to_a_plane(home, data, planes, capsys):
    control, plane = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    before = settings(home)
    assert run_helper(home).returncode == 0
    for record in ({"origin": None, "state": "unconfirmed", "pending": plane.url},
                   {"origin": plane.url, "state": "confirmed"}):
        _profile(home / "state", record, control.url)
        out = run_helper(home)
        assert out.returncode == 1 and out.stdout == "" and "telemetry is held" in out.stderr
        assert settings(home) == before  # a hold is temporary: nothing is removed


def test_the_helper_prints_the_key_for_the_confirmed_plane(home, data, planes, capsys):
    control, plane = planes
    _confirm(home, control, plane)
    assert enable(control, capsys) == 0
    assert json.loads(run_helper(home).stdout) == {"Authorization": "Bearer sk_good"}
    _profile(home / "state", {"origin": plane.url, "state": "unknown", "reason": "removed"}, control.url)
    assert run_helper(home).returncode == 1
    _profile(home / "state", {"origin": None, "state": "none", "previous": [plane.url]}, control.url)
    assert run_helper(home).returncode == 1  # the user left that plane: nothing more goes to it


@pytest.mark.parametrize("traces", ["on", "off"])
def test_session_start_moves_the_exporter_to_a_newly_confirmed_plane(home, data, planes, capsys, monkeypatch, traces):
    control, plane = planes
    listed, control.who["data_plane"] = control.who["data_plane"], None
    assert enable(control, capsys, traces=traces) == 0
    before = settings(home)["env"]
    control.who["data_plane"] = listed
    _confirm(home, control, plane)
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    save_option(home, "forgebench_url", control.url)
    assert otel.main(["setting"]) == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "telemetry is held" in message and "background" in message, message
    deadline = time.monotonic() + 30
    while not otel.signin_result_file().exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert otel.main(["announce"]) == 0
    assert "telemetry now goes to" in capsys.readouterr().out
    assert settings(home)["env"] == {**before, "OTEL_EXPORTER_OTLP_ENDPOINT": plane.url + "/v1/telemetry/otlp"}
    assert run_helper(home).returncode == 0 and plane.calls == []


def test_session_start_says_why_telemetry_is_held(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    _confirm(home, control, plane)
    assert enable(control, capsys) == 0
    _profile(home / "state", {"origin": plane.url, "state": "unknown", "reason": "removed"}, control.url)
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    save_option(home, "forgebench_url", control.url)
    calls = len(control.calls)
    assert otel.main(["setting"]) == 0
    assert "telemetry is held" in json.loads(capsys.readouterr().out)["systemMessage"]
    assert len(control.calls) == calls  # no network at session start
    assert otel.main(["status", "--url", control.url]) == 0
    assert "Held: " in capsys.readouterr().out


def test_traces_and_disable_keep_the_capture_policy_off_the_plane(home, data, planes, capsys):
    control, plane = planes
    _confirm(home, control, plane)
    assert enable(control, capsys) == 0
    assert otel.main(["traces", "off"]) == 0
    assert otel.main(["plan", "--url", control.url, "--traces", "on"]) == 0
    code = capsys.readouterr().out.split("Confirmation code: ")[1].split()[0]
    assert otel.main(["traces", "on", "--confirm", code]) == 0
    assert _exported(home) == plane.url + "/v1/telemetry/otlp"
    assert otel.main(["disable"]) == 0
    assert plane.calls == []
    assert control.mode == "local"  # enable made it "both"; disable keeps the local sync


def test_a_saved_plane_url_given_as_the_url_means_its_control_plane(home, data, planes, capsys):
    control, plane = planes
    _confirm(home, control, plane)
    assert otel.resolve_url(plane.url) == control.url


def test_the_helpers_managed_paths_are_the_launchers(tmp_path, monkeypatch):
    drop_in = tmp_path / "managed-settings.d"
    drop_in.mkdir()
    (drop_in / "50-forgebench.json").write_text("{}")
    monkeypatch.setattr(otel.rules, "system_managed_dir", lambda: tmp_path)
    assert otel.rules.managed_paths() == otel.launcher.managed_settings_paths()
    assert otel.rules.managed_paths()[-1] == drop_in / "50-forgebench.json"


def test_the_key_never_follows_a_redirect(planes):
    control, elsewhere = planes

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", elsewhere.url + self.path)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(otel.Refused, match="HTTP 302"):
            otel.whoami(f"http://127.0.0.1:{server.server_address[1]}", "sk_good")
    finally:
        server.shutdown()
    assert elsewhere.calls == []


def test_an_address_the_workspace_left_is_still_recognised(home, data, planes):
    control, plane = planes
    moved = "https://new.corp.test"
    _profile(home / "state", {"origin": moved, "state": "confirmed", "previous": [plane.url]}, control.url)
    exporter = {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": plane.url + "/v1/telemetry/otlp"}}
    assert otel.exporter_moved(exporter)[0] == moved


# --- an administrator's file that cannot be read may hold the pin ----------------------------------

needs_permissions = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file permissions")


@pytest.fixture
def unreadable(tmp_path):
    """Writes managed settings that cannot be read, in one of the two ways; restores permissions."""
    drop_in = tmp_path / "managed" / "managed-settings.d"

    def write(how):
        (tmp_path / "managed").mkdir(exist_ok=True)
        if how == "broken file":
            (tmp_path / "managed" / "managed-settings.json").write_text('{"env": {')
        else:
            drop_in.mkdir()
            (drop_in / "50-forgebench.json").write_text(json.dumps({"env": {"FORGEBENCH_DATA_PLANE_URL": PLANE}}))
            drop_in.chmod(0)

    yield write
    if drop_in.exists():
        drop_in.chmod(0o755)


UNREADABLE = ["broken file", pytest.param("unlistable drop-in", marks=needs_permissions)]


@posix_only
@pytest.mark.parametrize("planes_cli", [True, False])
@pytest.mark.parametrize("how", UNREADABLE)
def test_no_cli_is_started_while_the_pin_cannot_be_read(tmp_path, unreadable, how, planes_cli):
    unreadable(how)
    assert _sync(tmp_path, _env(tmp_path, _cli(tmp_path, planes=planes_cli))) is None


@pytest.mark.parametrize("how", UNREADABLE)
def test_the_helper_prints_no_key_while_the_pin_cannot_be_read(home, data, planes, capsys, unreadable, how):
    control, _ = planes
    control.who["data_plane"] = None
    assert enable(control, capsys) == 0
    assert run_helper(home).returncode == 0
    unreadable(how)
    out = run_helper(home)
    assert out.returncode == 1 and out.stdout == "" and "can't be read" in out.stderr


@pytest.mark.parametrize("system", ["Darwin", "Linux", "Windows"])
def test_every_reader_uses_the_clis_managed_settings_paths(monkeypatch, system):
    """``hooks.MANAGED_SETTINGS_PATHS`` in the CLI: on Windows, Program Files and never ProgramData."""
    monkeypatch.undo()  # the real directory, not the one the fixtures injected
    monkeypatch.setattr(otel.rules.platform, "system", lambda: system)
    expected = {"Darwin": "/Library/Application Support/ClaudeCode", "Linux": "/etc/claude-code",
                "Windows": r"C:\Program Files\ClaudeCode"}[system]
    for paths in (otel.managed_paths(), otel.rules.managed_paths(), otel.launcher.managed_settings_paths()):
        assert str(paths[0]) == str(Path(expected) / "managed-settings.json")


# --- an exporter the CLI wrote: the plugin cannot hold it ------------------------------------------


def _cli_exporter(home, control, plane, record):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "credentials.json").write_text(json.dumps({control.url: "sk_cli"}))
    _profile(home / "state", record, control.url)
    value = {"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                     "OTEL_EXPORTER_OTLP_ENDPOINT": control.url + "/v1/telemetry/otlp",
                     "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer sk_cli"}}
    write_settings(home, value)
    return value


@pytest.mark.parametrize("record", [{"origin": "plane", "state": "confirmed"},
                                    {"origin": None, "state": "unconfirmed", "pending": "plane"}],
                         ids=["confirmed", "unconfirmed"])
def test_a_cli_written_exporter_still_pointed_at_us_is_not_called_held(home, data, planes, capsys, monkeypatch,
                                                                       record):
    control, plane = planes
    before = _cli_exporter(home, control, plane, {k: plane.url if v == "plane" else v for k, v in record.items()})
    save_option(home, "forgebench_url", control.url)
    command = f"forgebench setup --tool claude_code --capture both --url {control.url}"

    def check(text):
        assert "still sends" in text and control.url in text and command in text, text
        assert "Held:" not in text and "already on" not in text

    assert otel.main(["status"]) == 0
    check(capsys.readouterr().out)
    for value in ("true", "false"):
        check(_setting(monkeypatch, capsys, value))
    assert otel.main(["switch", "on"]) == 0
    check(capsys.readouterr().out)
    assert settings(home)["env"] == before["env"] and plane.calls == []


# --- config.json belongs to the CLI too ------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="holds the CLI's flock")
def test_the_ownership_record_waits_for_the_clis_config_lock(home):
    import fcntl

    (home / "state").mkdir(exist_ok=True)
    config = home / "state" / "config.json"
    config.write_text("{}")
    with open(home / "state" / "config.lock", "a") as held:  # the CLI's locking.file_lock
        fcntl.flock(held, fcntl.LOCK_EX)
        writer = threading.Thread(target=otel.record, args=({"OTEL_LOGS_EXPORTER": "otlp"},), daemon=True)
        writer.start()
        writer.join(0.5)
        assert writer.is_alive() and config.read_text() == "{}"
        config.write_text(json.dumps({"data_planes": {CONTROL: CONFIRMED}}))  # what the CLI saved meanwhile
    writer.join(10)
    saved = json.loads(config.read_text())
    assert saved["data_planes"] == {CONTROL: CONFIRMED} and otel.OWNED_KEY in saved
