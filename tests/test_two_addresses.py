"""A workspace with its own deployment has two addresses (FB-2191): sign-in and settings stay on the
control plane, session sync and telemetry go to the data plane, and unknown means hold.

The saved profile is the forgebench CLI's ``config.json`` ``data_planes`` entry; the plugin only reads it.
Both "addresses" here are fake loopback servers, so every request each one received can be listed.
"""

from __future__ import annotations

import json
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from test_forgebench_otel import FakeServer, data, enable, home, otel, run_helper, settings, write_settings  # noqa: F401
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
            "FORGEBENCH_MANAGED_SETTINGS": str(tmp_path / "managed" / "managed-settings.json"),
            "FORGEBENCH_CLAUDE_SETTINGS": str(tmp_path / "claude" / "settings.json"),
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
    assert _run_hook(env).returncode == 0
    if not _wait_for(tmp_path / "done", 5):
        return None
    time.sleep(0.05)
    return (tmp_path / "argv").read_text().strip().split()[-1], (tmp_path / "plane").read_text()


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


@posix_only
@pytest.mark.parametrize("how", ["option", "profile", "pin", "env"])
def test_an_older_cli_is_sent_to_the_plane_never_the_control_plane(tmp_path, how):
    extra = {"FORGEBENCH_MCP_URL": "https://mcp.corp.test/mcp"}
    if how == "option":
        extra["CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL"] = PLANE
    elif how == "env":
        extra["FORGEBENCH_DATA_PLANE_URL"] = PLANE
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
        monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL", plane.url)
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
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_DATA_PLANE_URL", "https://other.test")
    assert otel.main(["plan", "--url", control.url]) == 2
    assert "administrator pinned" in capsys.readouterr().err


def test_a_workspace_without_a_plane_writes_the_same_files_and_makes_the_same_requests(home, data, capsys, planes):
    control, other = planes
    control.who = {"tenant_id": "t-1", "own_data_plane": False, "data_plane": None}
    assert enable(control, capsys) == 0
    assert _exported(home) == control.url + "/v1/telemetry/otlp"
    assert set(json.loads((home / "state" / "otel-helper.json").read_text())) == {"settings", "key_file"}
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
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", control.url)
    assert otel.main(["setting"]) == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "telemetry now goes to" in message, message
    assert settings(home)["env"] == {**before, "OTEL_EXPORTER_OTLP_ENDPOINT": plane.url + "/v1/telemetry/otlp"}
    assert run_helper(home).returncode == 0 and plane.calls == []


def test_session_start_says_why_telemetry_is_held(home, data, planes, capsys, monkeypatch):
    control, plane = planes
    _confirm(home, control, plane)
    assert enable(control, capsys) == 0
    _profile(home / "state", {"origin": plane.url, "state": "unknown", "reason": "removed"}, control.url)
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", control.url)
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
    for override in (str(tmp_path / "managed-settings.json"), ""):
        monkeypatch.setenv("FORGEBENCH_MANAGED_SETTINGS", override)
        assert otel.rules.managed_paths() == otel.launcher.managed_settings_paths()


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
