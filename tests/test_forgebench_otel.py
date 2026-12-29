"""Tests for ``scripts/forgebench_otel.py``: the plugin's opt-in OTel setup (FB-911).

Every test runs against a scratch HOME, CLAUDE_CONFIG_DIR, FORGEBENCH_STATE_DIR and
managed-settings path, and a fake Forgebench server on loopback. The browser sign-in
is replaced; everything else (settings merge, capture policy calls, ownership record)
runs for real.

The frozen digests pin compatibility with the forgebench CLI's
``_capture_otel_signature``: if either side changes, the other stops recognising
setups it did not write. Recomputed from the CLI (packages/cli-session-reviewer)
when this was written.
"""

from __future__ import annotations

import importlib.util
import json
import time
import os
import socket
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load():
    import sys
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("forgebench_otel", SCRIPTS / "forgebench_otel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


otel = _load()


def test_copilot_hook_without_arguments_is_quiet(monkeypatch, capsys):
    monkeypatch.setenv("COPILOT_HOOK_DIR", "/copilot/hooks")
    assert otel.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_command_line_without_arguments_reports_error(monkeypatch, capsys):
    monkeypatch.delenv("COPILOT_HOOK_DIR", raising=False)
    with pytest.raises(SystemExit) as error:
        otel.main([])
    assert error.value.code == 2
    assert "arguments are required" in capsys.readouterr().err


BASE_ENV = {"OTEL_RESOURCE_ATTRIBUTES": "team=pay", "FOO": "1"}
CLI_DIGEST_TRACES_ON = "6ceca9914ce09e58326c43a4ee67cf7d42e85d85e68700b97f105bfba1a064ee"
CLI_DIGEST_TRACES_OFF = "d4135cc42eff24a7d898d0a5b4e37c7d533df81b95e32d2119409c1c81360532"


class FakeServer:
    """Answers whoami, capture policy (GET/PATCH/ack) and telemetry status."""

    def __init__(self, override: bool = False):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.mode = "local"
        self.revision = 1
        self.override = override
        self.spans: str | None | bool = False  # False: an older server without the field
        self.who: dict = {}  # extra whoami fields: tenant_id, data_plane, own_data_plane
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def do_GET(self):  # noqa: N802
                fake.calls.append(("GET", self.path, None))
                if self.headers.get("Authorization") != "Bearer sk_good":
                    return self._send(401, {})
                if self.path.startswith("/v1/auth/whoami"):
                    return self._send(200, {"email": "dev@example.com", "scopes": ["sessions:write"], "slug": "acme",
                                            **fake.who})
                if self.path.startswith("/v1/sessions/capture-policy"):
                    return self._send(200, {"revision": fake.revision,
                                            "effective": {"mode": fake.mode, "revision": fake.revision}})
                if self.path.startswith("/v1/sessions/usage/telemetry/status"):
                    report = {"enabled": True, "last_received_at": "2026-12-03T10:00:00Z"}
                    if fake.spans is not False:
                        report["traces_last_received_at"] = fake.spans
                    return self._send(200, report)
                return self._send(404, {})

            def do_PATCH(self):  # noqa: N802
                body = self._body()
                fake.calls.append(("PATCH", self.path, body))
                fake.revision += 1
                if not fake.override:
                    fake.mode = body["mode"]
                return self._send(200, {"revision": fake.revision,
                                        "effective": {"mode": fake.mode, "revision": fake.revision}})

            def do_POST(self):  # noqa: N802
                fake.calls.append(("POST", self.path, self._body()))
                return self._send(200, {})

            def log_message(self, *_):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def acks(self):
        return [b for m, p, b in self.calls if m == "POST" and p.endswith("/ack")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)  # no real project settings around the tests
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr(otel.rules, "LOST", set())  # each hook is its own process
    monkeypatch.setenv("TEST_MANAGED_DIR", str(tmp_path / "managed"))  # for subprocesses (managed_shim)
    monkeypatch.setattr(otel.rules, "system_managed_dir", lambda: tmp_path / "managed")
    monkeypatch.delenv("FORGEBENCH_MCP_URL", raising=False)
    monkeypatch.delenv("FORGEBENCH_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", raising=False)
    monkeypatch.setattr(otel, "sign_in", lambda url, echo=print: "sk_good")
    TRANSCRIPT_JOBS.clear()  # the session start's detached transcript job: queued, run by run_transcript_jobs
    monkeypatch.setattr(otel, "start_background_transcript", lambda: TRANSCRIPT_JOBS.append(1), raising=False)
    return tmp_path


TRANSCRIPT_JOBS: list[int] = []


def run_transcript_jobs() -> int:
    """Run the transcript jobs the session start would have started in the background; how many."""
    started = len(TRANSCRIPT_JOBS)
    TRANSCRIPT_JOBS.clear()
    for _ in range(started):
        assert otel.main(["background-transcript"]) == 0
    return started


@pytest.fixture
def data(home, monkeypatch):
    """The plugin's data directory, as Claude Code exports it to hooks: helper mode."""
    path = home / "plugin-data"
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(path))
    return path


def run_helper(home):
    import subprocess
    shim = Path(__file__).resolve().parent / "managed_shim.py"
    return subprocess.run([sys.executable, str(shim), str(home / "state" / "forgebench_otel_headers.py")],
                          capture_output=True, text=True, timeout=20)


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.httpd.shutdown()


def settings(home) -> dict:
    return json.loads((home / "claude" / "settings.json").read_text())


def write_settings(home, value: dict) -> None:
    (home / "claude").mkdir(parents=True, exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps(value))


def plan_code(capsys) -> str:
    out = capsys.readouterr().out
    return out.split("Confirmation code: ")[1].split()[0]


def enable(server, capsys, traces="on"):
    assert otel.main(["plan", "--url", server.url, "--traces", traces]) == 0
    code = plan_code(capsys)
    return otel.main(["enable", "--url", server.url, "--traces", traces, "--confirm", code])


def test_enable_with_a_named_url_saves_it_for_session_sync(home, server, capsys):
    write_settings(home, {"pluginConfigs": {"forgebench@corp": {"options": {"sync": "true"}}}})
    assert enable(server, capsys) == 0
    assert settings(home)["pluginConfigs"] == {"forgebench@corp": {"options": {"sync": "true", "forgebench_url": server.url}}}


def test_with_saved_url_leaves_settings_alone_without_a_named_url():
    assert otel.with_saved_url({"a": 1}, None) == {"a": 1}
    assert otel.with_saved_url({}, "https://own.test")["pluginConfigs"] == {
        "forgebench@forgebench": {"options": {"forgebench_url": "https://own.test"}}}


def save_option(home, key, value):
    """The option as `claude plugin configure` saves it."""
    path = home / "claude" / "settings.json"
    document = json.loads(path.read_text()) if path.exists() else {}
    entry = document.setdefault("pluginConfigs", {}).setdefault("forgebench@forgebench", {})
    entry["options"] = {**entry.get("options", {}), key: value}
    write_settings(home, document)


def _setting(monkeypatch, capsys, value):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", value)
    assert otel.main(["setting"]) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out)["systemMessage"] if out else None


def test_setting_off_removes_forgebench_telemetry(home, data, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    capsys.readouterr()
    message = _setting(monkeypatch, capsys, "false")
    assert "Telemetry is off in the plugin settings, so it was removed" in message
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})
    assert "otelHeadersHelper" not in settings(home)
    assert not (data / "otel-key").exists()  # signed out
    assert _setting(monkeypatch, capsys, "false") is None  # already off: quiet


def test_setting_off_leaves_a_cli_static_exporter_alone(home, server, capsys, monkeypatch):
    """`forgebench setup --capture otel` writes a static header and the same ownership record.
    The option is off until the user opts in, so the hook must not delete the CLI's setup."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    # no data dir: the static exporter, in the CLI's usage-only shape (the CLI never writes traces)
    assert enable(server, capsys, traces="off") == 0
    before = settings(home)
    assert before["env"]["OTEL_EXPORTER_OTLP_HEADERS"] == "Authorization=Bearer sk_good"
    # the CLI's own key (the plugin's sign-in never writes it there) is what marks it as the CLI's
    (home / "state" / "credentials.json").write_text(json.dumps({server.url: "sk_good"}))
    capsys.readouterr()
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", lambda: [])
    assert otel.main(["setting"]) == 0
    capsys.readouterr()
    host = server.url.removeprefix("http://")
    assert _setting(monkeypatch, capsys, "false") == (
        f"forgebench · telemetry on → {host} · traces off · acme (set up by the forgebench CLI)")
    assert settings(home) == before


def test_setting_unset_is_off_and_starts_no_sign_in(home, capsys, monkeypatch):
    """Opt-in: a fresh install (no option saved, e.g. a shell install that never prompted)
    takes the manifest default, off, so no browser opens and nothing is written."""
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", lambda: [])  # no real managed file
    monkeypatch.setattr(otel.subprocess, "Popen", lambda *a, **k: pytest.fail("sign-in started"))
    assert otel.main(["setting"]) == 0
    assert capsys.readouterr().out.strip() == ""
    assert "env" not in (settings(home) if (home / "claude" / "settings.json").exists() else {})


def test_setting_on_without_setup_starts_one_background_sign_in(home, capsys, monkeypatch):
    spawned = []

    class FakeProc:
        def poll(self):
            return None

        def __init__(self, argv, stdout, **kwargs):
            spawned.append((argv, kwargs))
            self.pid = os.getpid()  # alive
            stdout.write("Opening your browser to sign in:\n  https://fb.example/v1/auth/oidc/login?redirect=x\n"
                         + otel.BROWSER_NOT_OPENED + "\n")
            stdout.flush()

    monkeypatch.setattr(otel.subprocess, "Popen", FakeProc)
    message = _setting(monkeypatch, capsys, "true")
    assert "https://fb.example/v1/auth/oidc/login?redirect=x" in message
    assert "/forgebench:telemetry finish" in message and "next Claude Code session" in message and "Within 2 minutes" in message
    [(argv, kwargs)] = spawned
    assert argv[2:4] == ["background-enable", "--nonce"] and kwargs["start_new_session"] is True
    assert json.loads(otel.signin_state_file().read_text())["nonce"] == argv[4]  # names this process only
    _setting(monkeypatch, capsys, "true")  # the first sign-in is still waiting: no second one
    assert len(spawned) == 1


def test_setting_says_so_when_the_browser_tab_opened(home, capsys, monkeypatch):
    class FakeProc:
        def poll(self):
            return None

        def __init__(self, argv, stdout, **kwargs):
            self.pid = os.getpid()
            stdout.write("  https://fb.example/v1/auth/oidc/login?redirect=x\n" + otel.BROWSER_OPENED + "\n")
            stdout.flush()

    monkeypatch.setattr(otel.subprocess, "Popen", FakeProc)
    message = _setting(monkeypatch, capsys, "true")
    assert "A sign-in tab has opened in your browser" in message
    assert "https://fb.example/v1/auth/oidc/login?redirect=x" in message  # the https sign-in link is the fallback
    assert "finish-sign-in" not in message


def _fake_signin(monkeypatch):
    spawned = []

    class FakeProc:
        def poll(self):
            return None

        def __init__(self, argv, stdout, **kwargs):
            spawned.append(argv)
            self.pid = os.getpid()
            stdout.write("  https://fb.example/v1/auth/oidc/login?redirect=x\n" + otel.BROWSER_NOT_OPENED + "\n")
            stdout.flush()

    monkeypatch.setattr(otel.subprocess, "Popen", FakeProc)
    return spawned


def test_switch_on_starts_the_sign_in_and_saves_the_setting(home, capsys, monkeypatch):
    spawned = _fake_signin(monkeypatch)
    assert otel.main(["switch", "on"]) == 0
    out = capsys.readouterr().out
    assert "Turn on Claude Code telemetry" in out and "/forgebench:telemetry finish <address>" in out
    assert len(spawned) == 1
    assert settings(home)["pluginConfigs"]["forgebench@forgebench"]["options"]["telemetry"] is True


def test_switch_on_when_already_on_says_so(home, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    capsys.readouterr()
    spawned = _fake_signin(monkeypatch)
    assert otel.main(["switch", "on"]) == 0
    assert "already on" in capsys.readouterr().out and not spawned


def test_switch_off_disables_and_saves_the_setting(home, server, capsys):
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert otel.main(["switch", "off"]) == 0
    assert "Disabled" in capsys.readouterr().out
    s = settings(home)
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in s.get("env", {})
    assert s["pluginConfigs"]["forgebench@forgebench"]["options"]["telemetry"] is False


def test_switch_finish_needs_the_address(capsys):
    assert otel.main(["switch", "finish"]) == 2
    assert "give the 'can't connect' address" in capsys.readouterr().err


def test_the_telemetry_command_runs_the_switch_before_the_model():
    """One command; its action is a !`...` line Claude Code runs when it is invoked, so the switch
    is deterministic and the model only shows the output. Arguments arrive as one quoted word."""
    root = Path(otel.__file__).resolve().parent.parent / "skills"
    assert [p.name for p in sorted(root.iterdir()) if "telemetry" in p.name] == ["telemetry"]
    text = (root / "telemetry" / "SKILL.md").read_text()
    assert "disable-model-invocation: true" in text and "allowed-tools: Bash(python3:*)" in text
    assert """!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" switch --data "${CLAUDE_PLUGIN_DATA}" '$ARGUMENTS' 2>&1 || true`""" in text


@pytest.mark.parametrize("typed, action", [("", "status"), ("ON", "on"), ("finish http://127.0.0.1:1/callback?code=x", "finish")])
def test_switch_splits_the_one_quoted_word(typed, action, monkeypatch):
    seen = {}
    monkeypatch.setattr(otel, "cmd_status", lambda a: seen.setdefault("a", a.action) and 0)
    monkeypatch.setattr(otel, "cmd_finish_sign_in", lambda a: seen.setdefault("a", (a.action, a.callback)) and 0)
    monkeypatch.setattr(otel, "save_telemetry_setting", lambda on: None)
    monkeypatch.setattr(otel, "start_background_sign_in", lambda: seen.setdefault("a", "on") or "card")
    monkeypatch.setattr(otel, "read_json", lambda p: {})
    otel.main(["switch", typed])
    got = seen["a"]
    assert (got[0] if isinstance(got, tuple) else got) == action
    if action == "finish":
        assert got[1] == "http://127.0.0.1:1/callback?code=x"


def test_switch_rejects_an_unknown_action(capsys):
    assert otel.main(["switch", "maybe"]) == 2
    assert "use on, off, status or finish" in capsys.readouterr().err


def test_background_enable_turns_telemetry_on_without_a_typed_code(home, server, monkeypatch, capsys):
    save_option(home, "forgebench_url", server.url)
    otel.write_json(otel.signin_state_file(), {"pid": 1, "at": 0})
    assert otel.main(["background-enable"]) == 0
    env = settings(home)["env"]
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == server.url + "/v1/telemetry/otlp"
    assert env["OTEL_LOG_USER_PROMPTS"] == "1"  # traces on
    # traces are on by default when the plugin turns telemetry on, not only usage
    assert env["OTEL_TRACES_EXPORTER"] == "otlp" and env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
    assert not otel.signin_state_file().exists()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("saved", [None, True, False])
def test_background_enable_scopes_transcript_consent(home, transcript_server, monkeypatch, reverse, saved):
    server = transcript_server
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", raising=False)
    own = {"telemetry": True, "forgebench_url": server.url}
    if saved is not None:
        own["transcript_traces"] = saved
    entries = [
        ("forgebench@forgebench", {"options": own}),
        ("forgebench@forgebench-dev", {"options": {"telemetry": False, "transcript_traces": not saved}}),
    ]
    write_settings(home, {"pluginConfigs": dict(reversed(entries) if reverse else entries)})
    assert otel.main(["background-enable"]) == 0
    assert server.transcript is (saved is True)
    assert otel.hook_traces(settings(home)["env"]) is (saved is True)


def test_setting_on_when_already_set_up_shows_one_status_line(home, data, server, capsys, monkeypatch):
    """Set up: no sign-in, one line naming the host, traces and workspace (whoami's slug, saved
    at enable). Local files only: SessionStart makes no network call for it."""
    assert enable(server, capsys) == 0
    capsys.readouterr()
    calls = len(server.calls)
    message = _setting(monkeypatch, capsys, "true")
    assert message == f"forgebench · telemetry on → {server.url.removeprefix('http://')} · traces on · acme"
    assert "\n" not in message and "sk_" not in message and "Bearer" not in message
    assert len(server.calls) == calls  # no network on the hot path
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in settings(home)["env"]


def test_status_line_names_only_the_host_never_the_path_or_credentials(home, monkeypatch, capsys):
    env = otel.apply_env({}, "https://user:pw@api.staging.forgebench.ai", "sk_secret", None, "d", True)
    write_settings(home, {"env": env})
    otel.write_json(otel.status_file(), {"workspace": "acme"})
    message = _setting(monkeypatch, capsys, "true")
    assert message == "forgebench · telemetry on → api.staging.forgebench.ai · traces on · acme"
    assert "sk_secret" not in message and "pw" not in message and "/v1/telemetry" not in message


def test_status_line_without_a_saved_workspace_leaves_it_out(home, monkeypatch, capsys):
    write_settings(home, {"env": otel.apply_env({}, "https://fb.example", "sk_x", None, "d", True)})
    assert _setting(monkeypatch, capsys, "true") == "forgebench · telemetry on → fb.example · traces on"


def test_status_line_warns_when_traces_are_off(home, server, capsys, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    assert enable(server, capsys, traces="off") == 0
    capsys.readouterr()
    message = _setting(monkeypatch, capsys, "true")
    assert message.startswith("forgebench · warning: traces off, usage only → ")
    assert "/forgebench:telemetry off, then on" in message and "\n" not in message


def test_status_line_warns_when_another_exporter_is_set(home, capsys, monkeypatch):
    write_settings(home, {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://other.example/otlp?token=abc"}})
    message = _setting(monkeypatch, capsys, "true")
    assert message == ("forgebench · warning: telemetry not sent to Forgebench: Claude Code exports to "
                       "other.example; remove that exporter to use Forgebench")


def test_status_line_warns_when_managed_settings_own_telemetry(home, capsys, monkeypatch):
    write_settings(home, {"env": otel.apply_env({}, "https://fb.example", "sk_x", None, "d", True)})
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir(parents=True)
    managed.write_text(json.dumps({"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://corp.example"}}))
    message = _setting(monkeypatch, capsys, "true")
    assert message.startswith("forgebench · warning: telemetry not set up by Forgebench: your organisation's managed")
    assert str(managed) not in message


def test_disable_forgets_the_saved_workspace(home, server, capsys):
    assert enable(server, capsys) == 0
    assert json.loads(otel.status_file().read_text()) == {"workspace": "acme"}
    assert otel.main(["disable"]) == 0
    assert not otel.status_file().exists()


def test_setting_leaves_another_exporter_alone(home, capsys, monkeypatch):
    write_settings(home, {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://other.example/otlp"}})
    assert _setting(monkeypatch, capsys, "false") is None
    assert settings(home)["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "https://other.example/otlp"


# ----------------------------------------------------------------- CLI compatibility


@pytest.mark.parametrize("traces, digest", [(True, CLI_DIGEST_TRACES_ON), (False, CLI_DIGEST_TRACES_OFF)])
def test_env_and_digest_match_the_cli(traces, digest):
    env = otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", traces)
    assert otel.signature(env) == digest
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=pay,enduser.id=a%2Cb@x.com,forgebench.device.id=dev-1"
    assert env["OTEL_TRACES_EXPORTER"] == ("otlp" if traces else "none")
    assert ("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" in env) is traces


def test_remove_keeps_foreign_keys():
    env = otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "dev@x.com", "dev-1", True)
    assert otel.remove_env(env) == {"OTEL_RESOURCE_ATTRIBUTES": "team=pay", "FOO": "1"}


# ----------------------------------------------------------------- flows


def test_enable_requires_the_plan_code(home, server, capsys):
    assert otel.main(["enable", "--url", server.url, "--confirm", "deadbeef"]) == 2
    assert "run `plan` first" in capsys.readouterr().err
    assert not (home / "claude" / "settings.json").exists()
    assert server.calls == []


def test_plan_shows_fields_and_masks_the_key(home, server, capsys):
    write_settings(home, {"theme": "dark"})
    assert otel.main(["plan", "--url", server.url]) == 0
    out = capsys.readouterr().out
    assert "OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer sk_…" in out
    assert "tool call's command" in out and "Confirmation code:" in out
    assert settings(home) == {"theme": "dark"}  # plan writes nothing


def test_enable_writes_env_preserves_settings_and_acks(home, server, capsys):
    write_settings(home, {"theme": "dark", "env": {"FOO": "1"}})
    assert enable(server, capsys) == 0
    value = settings(home)
    env = value["env"]
    assert value["theme"] == "dark" and env["FOO"] == "1"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == server.url + "/v1/telemetry/otlp"
    assert env["OTEL_EXPORTER_OTLP_HEADERS"] == "Authorization=Bearer sk_good"
    assert env["OTEL_LOG_TOOL_CONTENT"] == "1" and env["OTEL_TRACES_EXPORTER"] == "otlp"
    device = (home / "state" / "device_id").read_text().strip()
    assert f"forgebench.device.id={device}" in env["OTEL_RESOURCE_ATTRIBUTES"]
    assert "enduser.id=dev@example.com" in env["OTEL_RESOURCE_ATTRIBUTES"]
    # was local: keep local sync running alongside
    patch = next(b for m, _, b in server.calls if m == "PATCH")
    assert patch["mode"] == "both" and patch["device_id"] == device and patch["scope"] == "me"
    assert server.acks()[-1]["status"] == "applied"
    recorded = json.loads((home / "state" / "config.json").read_text())
    assert recorded["capture_owned_otel_signatures"]["claude_code"] == otel.signature(env)
    assert oct((home / "claude" / "settings.json").stat().st_mode & 0o777) == "0o600"
    assert "sk_good" not in capsys.readouterr().out


def test_traces_off_keeps_usage(home, server, capsys):
    assert enable(server, capsys) == 0
    assert otel.main(["traces", "off"]) == 0
    env = settings(home)["env"]
    assert env["OTEL_TRACES_EXPORTER"] == "none" and env["OTEL_LOGS_EXPORTER"] == "otlp"
    assert "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" not in env and "OTEL_LOG_TOOL_CONTENT" not in env
    assert env["OTEL_LOG_USER_PROMPTS"] == "false"
    # still ours after the change, so a later disable works
    assert otel.main(["disable"]) == 0


def test_traces_on_needs_a_plan(home, server, capsys):
    assert enable(server, capsys, traces="off") == 0
    assert otel.main(["traces", "on"]) == 2
    assert settings(home)["env"]["OTEL_TRACES_EXPORTER"] == "none"


def test_disable_removes_only_ours_and_returns_to_local(home, server, capsys):
    write_settings(home, {"env": {"FOO": "1", "OTEL_RESOURCE_ATTRIBUTES": "team=pay"}})
    assert enable(server, capsys) == 0
    assert otel.main(["disable"]) == 0
    assert settings(home)["env"] == {"FOO": "1", "OTEL_RESOURCE_ATTRIBUTES": "team=pay"}
    assert server.mode == "local"  # was local before enable (enable chose both)
    assert "capture_owned_otel_signatures" not in json.loads((home / "state" / "config.json").read_text())


def test_refuses_another_exporter(home, server, capsys):
    write_settings(home, {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.corp.example"}})
    assert otel.main(["plan", "--url", server.url]) == 2
    assert "left untouched" in capsys.readouterr().err
    assert otel.main(["disable"]) == 2
    assert settings(home)["env"] == {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.corp.example"}


def test_refuses_managed_telemetry(home, server, capsys):
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir()
    managed.write_text(json.dumps({"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "1"}}))
    assert otel.main(["plan", "--url", server.url]) == 2
    assert "managed settings" in capsys.readouterr().err


def test_refuses_a_hand_edited_forgebench_exporter(home, server, capsys):
    assert enable(server, capsys) == 0
    value = settings(home)
    value["env"]["OTEL_LOGS_EXPORT_INTERVAL"] = "1000"
    write_settings(home, value)
    assert otel.main(["traces", "off"]) == 2
    assert otel.main(["disable"]) == 2
    assert settings(home)["env"]["OTEL_LOGS_EXPORT_INTERVAL"] == "1000"


def test_workspace_override_writes_nothing(home, capsys):
    fake = FakeServer(override=True)
    try:
        assert enable(fake, capsys) == 2
        assert "overrides" in capsys.readouterr().err
        assert not (home / "claude" / "settings.json").exists()
        assert fake.acks()[-1]["status"] == "conflict"
    finally:
        fake.httpd.shutdown()


def test_status_separates_configured_from_received(home, server, capsys):
    assert otel.main(["status", "--url", server.url]) == 0
    assert "Configured: no" in capsys.readouterr().out
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert otel.main(["status", "--url", server.url]) == 0
    out = capsys.readouterr().out
    assert "Configured: yes" in out and "traces on" in out
    assert "Received by Forgebench: usage last at 2026-12-03T10:00:00Z" in out
    assert "traces not reported by this server" in out


def test_refuses_plain_http_off_loopback(home, capsys):
    assert otel.main(["plan", "--url", "http://fb.example"]) == 2
    assert "https" in capsys.readouterr().err


def test_invalid_settings_json_is_left_alone(home, server, capsys):
    (home / "claude").mkdir()
    (home / "claude" / "settings.json").write_text("{not json")
    assert otel.main(["plan", "--url", server.url]) == 2
    assert (home / "claude" / "settings.json").read_text() == "{not json"


def test_disable_turns_otel_only_off(home, server, capsys):
    server.mode = "otel"
    assert enable(server, capsys) == 0
    assert otel.main(["disable"]) == 0
    assert server.mode == "off"


@pytest.mark.parametrize("picked", ["local", "off"])
def test_disable_keeps_a_mode_without_otel_as_it_is(home, server, capsys, picked):
    """FB-2429: a device whose mode was set to local (session sync only) or off elsewhere after
    enable keeps it: turning telemetry off is not a reason to stop session sync."""
    assert enable(server, capsys) == 0
    server.mode = picked  # chosen in the console or the CLI meanwhile
    patches = [c for c in server.calls if c[0] == "PATCH"]
    assert otel.main(["disable"]) == 0
    assert server.mode == picked
    assert [c for c in server.calls if c[0] == "PATCH"] == patches  # nothing asked of the server


def _policy_reads_fail(monkeypatch, failures: int) -> None:
    """The next ``failures`` capture-policy GETs fail as if the network dropped."""
    real, left = otel.http, [failures]

    def flaky(url, *a, **k):
        if "capture-policy?" in url and left[0] > 0:
            left[0] -= 1
            raise OSError("connection reset")
        return real(url, *a, **k)

    monkeypatch.setattr(otel, "http", flaky)


def test_disable_writes_nothing_when_the_mode_cannot_be_read(home, server, capsys, monkeypatch):
    """FB-2429 review F1: "off" written blind would stop a local device's session sync."""
    assert enable(server, capsys) == 0
    server.mode = "local"
    patches = [c for c in server.calls if c[0] == "PATCH"]
    _policy_reads_fail(monkeypatch, 2)
    capsys.readouterr()
    assert otel.main(["disable"]) == 0
    assert server.mode == "local" and [c for c in server.calls if c[0] == "PATCH"] == patches
    assert "capture mode was not changed: it could not be read" in capsys.readouterr().out


def test_disable_reads_the_mode_again_once(home, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    server.mode = "local"
    _policy_reads_fail(monkeypatch, 1)
    assert otel.main(["disable"]) == 0
    assert server.mode == "local"
    server.mode = "both"  # and a read that works on the retry still maps both -> local
    assert enable(server, capsys) == 0
    server.mode = "both"
    _policy_reads_fail(monkeypatch, 1)
    assert otel.main(["disable"]) == 0
    assert server.mode == "local"


@pytest.mark.parametrize("before, after", [("both", "local"), ("otel", "off")])
def test_disable_stops_otel_and_keeps_session_sync(home, server, capsys, before, after):
    assert enable(server, capsys) == 0
    server.mode = before
    assert otel.main(["disable"]) == 0
    assert server.mode == after


def test_url_comes_from_plugin_config_in_settings(home, server, capsys):
    write_settings(home, {"pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": server.url}}}})
    assert otel.main(["plan"]) == 0
    assert f"Telemetry goes to {server.url}/v1/telemetry/otlp" in capsys.readouterr().out


def test_url_option_env_beats_the_saved_one_unless_a_project_names_it(home, server, monkeypatch, capsys):
    """Claude Code exports the user's saved value this way, and 0.3.7 took a wrapper's or CI's."""
    write_settings(home, {"pluginConfigs": {"forgebench@x": {"options": {"forgebench_url": "https://saved.example"}}}})
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", server.url)
    assert otel.main(["plan"]) == 0
    assert server.url in capsys.readouterr().out
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": "x"}}))
    monkeypatch.chdir(home)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", server.url)
    assert otel.main(["plan"]) == 0
    assert "https://saved.example" in capsys.readouterr().out


@pytest.mark.parametrize("spans, line", [
    (None, "Received by Forgebench: traces nothing yet"),
    ("2026-12-03T10:00:01Z", "Received by Forgebench: traces last at 2026-12-03T10:00:01Z"),
])
def test_status_reports_span_receipt_separately(home, server, capsys, spans, line):
    server.spans = spans
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert otel.main(["status", "--url", server.url]) == 0
    out = capsys.readouterr().out
    assert line in out and "usage last at 2026-12-03T10:00:00Z" in out


# ----------------------------------------------------------------- sign-in landing page


def _run_sign_in(monkeypatch, callback_query: str, extra_paths=()):
    """Drive the real loopback sign-in: the 'browser' hits the callback port."""
    import urllib.error
    import urllib.request

    seen: dict = {}

    def browser(login_url):
        redirect = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)["redirect"][0]

        def visit():
            for path in extra_paths:  # stray requests must not end the wait
                try:
                    urllib.request.urlopen(redirect.replace("/callback", path), timeout=5)
                except urllib.error.HTTPError as exc:
                    seen.setdefault("stray", []).append(exc.code)
            try:
                with urllib.request.urlopen(f"{redirect}?{callback_query}", timeout=5) as response:
                    seen["status"], seen["type"] = response.status, response.headers["Content-Type"]
                    seen["body"] = response.read().decode()
            except urllib.error.HTTPError as exc:
                seen["status"] = exc.code
        seen["thread"] = threading.Thread(target=visit, daemon=True)
        seen["thread"].start()
        return True

    monkeypatch.setattr(otel.webbrowser, "open", browser)
    monkeypatch.setattr(otel, "http", lambda url, method="GET", body=None, token=None, timeout=15:
                        seen.setdefault("exchange", body) and {"api_key": "sk_good"})
    return seen



def test_sign_in_success_page_matches_the_cli_theme(monkeypatch):
    seen = _run_sign_in(monkeypatch, "code=abc123", extra_paths=("/favicon.ico",))
    assert otel.sign_in("https://fb.example", echo=lambda *_: None) == "sk_good"
    seen["thread"].join(5)
    assert seen["stray"] == [404]
    assert seen["status"] == 200 and seen["type"] == "text/html; charset=utf-8"
    body = seen["body"]
    assert "You&#x27;re signed in" in body and "fb-alert--success" in body
    assert "Return to Claude Code: it says there when telemetry is set up" in body
    assert "forgebench Claude Code plugin sign-in" in body
    assert "data:image/png;base64," in body and "__HERO__" not in body  # logo and hero inlined
    assert seen["exchange"]["code"] == "abc123" and seen["exchange"]["hostname"].endswith("-claude-plugin")


def test_sign_in_error_page_escapes_and_stops_the_wait(monkeypatch):
    seen = _run_sign_in(monkeypatch, "error=" + urllib.parse.quote("<b>access_denied</b>"))
    with pytest.raises(otel.Refused, match="browser sign-in failed"):
        otel.sign_in("https://fb.example", echo=lambda *_: None)
    seen["thread"].join(5)
    assert seen["status"] == 200 and "fb-alert--error" in seen["body"] and "Sign-in failed" in seen["body"]
    assert "<b>access_denied</b>" not in seen["body"] and "&lt;b&gt;access_denied&lt;/b&gt;" in seen["body"]
    assert "exchange" not in seen


def test_callback_without_a_code_is_a_400(monkeypatch):
    monkeypatch.setattr(otel, "LOGIN_TIMEOUT", 2)
    seen = _run_sign_in(monkeypatch, "state=x")
    with pytest.raises(otel.Refused, match="did not finish"):
        otel.sign_in("https://fb.example", echo=lambda *_: None)
    seen["thread"].join(5)
    assert seen["status"] == 400


def test_sign_in_link_reaches_a_file_stdout_before_the_wait_ends(tmp_path):
    """Under Claude Code stdout is a file: the link must be there while sign-in waits,
    not only after the timeout (block buffering used to hold it back)."""
    import subprocess
    import time as _time

    scripts = Path(otel.__file__).resolve().parent
    out = tmp_path / "out.txt"
    code = ("import sys, webbrowser; sys.path.insert(0, sys.argv[1]); import forgebench_otel as o; "
            "webbrowser.open = lambda *_: False; o.LOGIN_TIMEOUT = 30; o.sign_in('https://fb.example')")
    with out.open("w") as stream:
        proc = subprocess.Popen([sys.executable, "-c", code, str(scripts)], stdout=stream, stderr=subprocess.STDOUT)
        try:
            deadline = _time.monotonic() + 20
            while "oidc/login" not in out.read_text() and _time.monotonic() < deadline:
                _time.sleep(0.1)
            text = out.read_text()
            assert proc.poll() is None, "sign-in should still be waiting"
            assert "oidc/login" in text and "finish-sign-in" in text
        finally:
            proc.kill()
            proc.wait()


def test_finish_sign_in_hands_a_remote_browser_callback_to_the_wait(monkeypatch, capsys):
    """A browser on another machine cannot reach the loopback port; the user copies the
    'can't connect' address and finish-sign-in replays it on this machine."""
    seen = {}

    def remote_browser(login_url):  # never visits: it is on another machine
        redirect = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)["redirect"][0]
        seen["thread"] = threading.Thread(
            target=lambda: seen.setdefault("rc", otel.main(["finish-sign-in", f"{redirect}?code=abc123"])), daemon=True)
        seen["thread"].start()
        return False

    monkeypatch.setattr(otel.webbrowser, "open", remote_browser)
    monkeypatch.setattr(otel, "http", lambda url, method="GET", body=None, token=None, timeout=15:
                        seen.setdefault("exchange", body) and {"api_key": "sk_good"})
    assert otel.sign_in("https://fb.example", echo=lambda *_: None) == "sk_good"
    seen["thread"].join(5)
    assert seen["rc"] == 0 and seen["exchange"]["code"] == "abc123"
    assert "handed to the waiting setup" in capsys.readouterr().out


@pytest.mark.parametrize("address", [
    "https://127.0.0.1:5000/callback?code=x",
    "http://evil.example:5000/callback?code=x",
    "http://127.0.0.1:5000/other?code=x",
    "http://127.0.0.1/callback?code=x",
    "http://127.0.0.1:5000/callback",
])
def test_finish_sign_in_accepts_only_the_loopback_callback(address, capsys):
    assert otel.main(["finish-sign-in", address]) == 2
    assert "not the sign-in callback address" in capsys.readouterr().err


def test_finish_sign_in_without_a_waiting_setup_says_so(capsys):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert otel.main(["finish-sign-in", f"http://127.0.0.1:{port}/callback?code=x"]) == 2
    assert "no sign-in is waiting" in capsys.readouterr().err


def test_sign_in_shows_the_https_sign_in_link_not_a_loopback_one(monkeypatch):
    """The loopback listener is only the OAuth redirect target: its root is not a page to open
    (404, no redirect), and the link printed first is the https sign-in page on the host."""
    import urllib.error
    import urllib.request

    seen = {}

    def browser(login_url):
        redirect = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)["redirect"][0]
        root = redirect.removesuffix("/callback") + "/"

        def visit():
            try:
                urllib.request.urlopen(root, timeout=5)
            except urllib.error.HTTPError as exc:
                seen["status"] = exc.code
            urllib.request.urlopen(f"{redirect}?code=abc", timeout=5).read()
        seen["thread"] = threading.Thread(target=visit, daemon=True)
        seen["thread"].start()
        seen["login"] = login_url
        return True

    monkeypatch.setattr(otel.webbrowser, "open", browser)
    monkeypatch.setattr(otel, "http", lambda *a, **k: {"api_key": "sk_good"})
    lines = []
    assert otel.sign_in("https://fb.example", echo=lines.append) == "sk_good"
    seen["thread"].join(5)
    assert seen["status"] == 404
    assert seen["login"].startswith("https://fb.example/v1/auth/oidc/login?")
    assert lines[0].split()[-1] == seen["login"]
    assert not hasattr(otel, "SHORT_LINK_LABEL")


@pytest.mark.parametrize("opened", [True, False])
def test_sign_in_card_shows_no_loopback_address(opened):
    link = ("https://api.staging.forgebench.ai/v1/auth/oidc/login?"
            + urllib.parse.urlencode({"redirect": "http://127.0.0.1:53265/callback", "cli_challenge": "c" * 43}))
    card = otel.sign_in_card(link, opened)
    assert "http://127.0.0.1" not in card
    assert any(line.strip() == link for line in card.splitlines())  # on its own line: clickable


def test_compiled_python_is_not_tracked():
    import subprocess

    root = Path(__file__).resolve().parent.parent
    tracked = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=False).stdout.split()
    if not tracked:
        pytest.skip("not a git checkout")
    assert not [p for p in tracked if "__pycache__" in p or p.endswith(".pyc")]


# --------------------------------------------------------------------------- headers helper


def test_enable_with_plugin_data_keeps_the_key_out_of_settings(home, data, server, capsys):
    assert enable(server, capsys) == 0
    s = settings(home)
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in s["env"]
    assert s["otelHeadersHelper"] == otel.shlex.quote(str(home / "state" / "forgebench_otel_headers.py"))
    assert "sk_good" not in json.dumps(s)
    key = data / "otel-key"
    assert key.read_text().strip() == "sk_good" and (key.stat().st_mode & 0o777) == 0o600
    assert otel.owned(s["env"])  # the CLI-compatible ownership record covers the helper setup
    result = run_helper(home)
    assert result.returncode == 0 and json.loads(result.stdout) == {"Authorization": "Bearer sk_good"}


def test_status_reads_the_key_from_the_helper(home, data, server, capsys):
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert otel.main(["status", "--url", server.url]) == 0
    out = capsys.readouterr().out
    assert "Key: held by the forgebench plugin (present)" in out and "usage last at" in out


@pytest.mark.parametrize("change", ["uninstalled", "disabled", "telemetry_off"])
def test_helper_stops_and_removes_the_export(home, data, server, capsys, change):
    write_settings(home, {"enabledPlugins": {"forgebench@forgebench": True}, "theme": "dark",
                          "env": {"FOO": "1", "OTEL_RESOURCE_ATTRIBUTES": "team=pay"}})
    assert enable(server, capsys) == 0
    s = settings(home)
    if change == "uninstalled":
        import shutil
        shutil.rmtree(data)  # Claude Code deletes the data dir on uninstall
    elif change == "disabled":
        s["enabledPlugins"]["forgebench@forgebench"] = False
    else:
        s["pluginConfigs"] = {"forgebench@forgebench": {"options": {"telemetry": False}}}
    write_settings(home, s)
    result = run_helper(home)
    assert result.returncode == 1 and result.stdout == ""  # never headers: Claude Code then sends nothing
    assert "telemetry export stopped" in result.stderr
    after = settings(home)
    assert "otelHeadersHelper" not in after
    assert after["env"] == {"FOO": "1", "OTEL_RESOURCE_ATTRIBUTES": "team=pay"}
    assert after["theme"] == "dark"
    assert "claude_code" not in (json.loads((home / "state" / "config.json").read_text())
                                 .get("capture_owned_otel_signatures") or {})


def test_helper_never_touches_settings_that_no_longer_name_it(home, data, server, capsys):
    assert enable(server, capsys) == 0
    s = settings(home)
    s["otelHeadersHelper"] = "/opt/other/helper"
    write_settings(home, s)
    import shutil
    shutil.rmtree(data)
    assert run_helper(home).returncode == 1
    assert settings(home) == s


def test_helper_removes_the_same_keys_as_disable():
    helper = importlib.util.spec_from_file_location("helper", SCRIPTS / "forgebench_otel_headers.py")
    module = importlib.util.module_from_spec(helper)
    helper.loader.exec_module(module)
    assert set(module.REMOVED_ENV) == {*otel.OTEL_ENV_KEYS, otel.TRACE_BETA_KEY, otel.TOOL_CONTENT_KEY}
    assert set(module.CONTENT_KEYS) | {"OTEL_LOG_TOOL_CONTENT"} == set(otel.CONTENT_ON)
    full = otel.apply_env(BASE_ENV, "https://fb.example", "sk", "a@b.c", "dev-1", True)
    assert module.without_export({"env": full}) == {"env": otel.remove_env(full)}


@pytest.mark.parametrize("same_profile", [True, False])
def test_ambiguous_legacy_helper_upgrade_holds_only_the_matching_profile(
        home, data, server, monkeypatch, capsys, same_profile):
    env = otel.apply_env({}, "https://api.forgebench.ai", "fake", None, "test", True)
    env.pop("OTEL_EXPORTER_OTLP_HEADERS")
    local = {"env": env, otel.HELPER_SETTING: otel.helper_command(), "pluginConfigs": {
        "forgebench@forgebench": {"options": {"telemetry": True}},
        "forgebench@forgebench-dev": {"options": {"telemetry": False}},
    }}
    write_settings(home, local)
    otel.record(env)
    key_path = data / otel.KEY_FILE
    data.mkdir(exist_ok=True)
    key_path.write_text("fake")
    record = {"settings": str(otel.settings_path() if same_profile else home / "other.json"),
              "key_file": str(key_path), "control": server.url}
    record_path = otel.state_dir() / otel.HELPER_CONFIG
    otel.write_json(record_path, record)
    sentinel = b"# legacy executable sentinel"
    otel.helper_path().write_bytes(sentinel)
    assert otel.main(["setting"]) == 0
    message = capsys.readouterr().out
    assert settings(home) == local and key_path.read_text() == "fake"
    if not same_profile:
        assert otel.helper_path().read_bytes() == sentinel
        return
    assert otel.helper_path().read_bytes() == otel.HELPER_SOURCE.read_bytes()
    assert "ambiguous" in message and "Remove" in message
    with monkeypatch.context() as helper_context:
        helper_context.setattr(otel.rules, "__file__", str(otel.helper_path()))
        assert otel.rules.main() == 1
    helper = capsys.readouterr()
    assert "ambiguous" in helper.err and not helper.out
    assert settings(home) == local and key_path.read_text() == "fake"
    assert otel.read_json(record_path) == {**record, otel.rules.LEGACY_OWNER_UNRESOLVED: True}
    # Removing an edition does not assign its legacy key to the remaining edition.
    write_settings(home, {**local, "pluginConfigs": {"forgebench@forgebench": local["pluginConfigs"]["forgebench@forgebench"]}})
    with monkeypatch.context() as helper_context:
        helper_context.setattr(otel.rules, "__file__", str(otel.helper_path()))
        assert otel.rules.main() == 1 and not capsys.readouterr().out
    assert otel.main(["disable"]) == 2
    assert "Remove its otelHeadersHelper" in capsys.readouterr().err

    # Follow the local recovery instructions. Keep the plugin settings and key.
    write_settings(home, {"pluginConfigs": local["pluginConfigs"]})
    original_key = key_path.read_text()
    assert enable(server, capsys) == 0
    updated = otel.read_json(record_path)
    assert updated["plugin_entry"] == "forgebench@forgebench"
    assert otel.rules.LEGACY_OWNER_UNRESOLVED not in updated
    assert updated["control"] == server.url
    assert original_key == "fake" and otel.current_key(settings(home)) == "sk_good"
    assert [p for m, p, _ in server.calls if m == "GET" and p == "/v1/auth/whoami"] == ["/v1/auth/whoami"]


def test_preflight_refuses_another_headers_helper(home, server, capsys):
    write_settings(home, {"otelHeadersHelper": "/opt/vendor/headers.sh"})
    assert otel.main(["plan", "--url", server.url]) == 2
    assert "otelHeadersHelper" in capsys.readouterr().err


def test_preflight_refuses_a_managed_headers_helper(home, server, capsys):
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir(parents=True)
    managed.write_text(json.dumps({"otelHeadersHelper": "/opt/corp/headers.sh"}))
    assert otel.main(["plan", "--url", server.url]) == 2
    assert "managed settings" in capsys.readouterr().err


def test_setting_on_signs_in_again_when_the_key_is_gone(home, data, server, capsys, monkeypatch):
    """Reinstalled: the settings still name the helper, but the new data dir has no key."""
    assert enable(server, capsys) == 0
    import shutil
    shutil.rmtree(data)
    started = []
    monkeypatch.setattr(otel, "start_background_sign_in", lambda: started.append(1) or "card")
    capsys.readouterr()
    assert _setting(monkeypatch, capsys, "true") == "card"
    assert started == [1]


def test_enable_reuses_the_saved_key_after_a_disable_and_enable(home, data, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    s = settings(home)
    s["enabledPlugins"] = {"forgebench@forgebench": False}
    write_settings(home, s)
    assert run_helper(home).returncode == 1  # cleaned up; the key stays in the data dir
    s = settings(home)
    s["enabledPlugins"]["forgebench@forgebench"] = True
    write_settings(home, s)
    monkeypatch.setattr(otel, "sign_in", lambda url, echo=print: pytest.fail("signed in again"))
    capsys.readouterr()
    assert enable(server, capsys) == 0
    assert settings(home)["otelHeadersHelper"]



# --------------------------------------------------------------------------- sign-in done notice


def _background(home, server, monkeypatch, sign_in=None):
    save_option(home, "forgebench_url", server.url)
    if sign_in:
        monkeypatch.setattr(otel, "sign_in", sign_in)
    return otel.main(["background-enable"])


def test_background_enable_saves_the_outcome_and_announce_shows_it_once(home, data, server, capsys, monkeypatch):
    assert _background(home, server, monkeypatch) == 0
    capsys.readouterr()
    assert otel.main(["announce"]) == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "sign-in complete" in message and "/exit" in message and "next Claude Code session" in message
    assert otel.main(["announce"]) == 0
    assert capsys.readouterr().out == ""  # once


def test_a_failed_sign_in_is_announced_too(home, data, server, capsys, monkeypatch):
    def refused(url, echo=print):
        raise otel.Refused("the browser sign-in did not finish within 5 minutes; nothing was changed")
    assert _background(home, server, monkeypatch, refused) == 2
    capsys.readouterr()
    otel.main(["announce"])
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "not set up" in message and "5 minutes" in message and "/forgebench:telemetry on" in message


def test_wait_sign_in_wakes_the_session_when_the_sign_in_ends(home, data, server, capsys, monkeypatch):
    otel.write_json(otel.signin_state_file(), {"pid": os.getpid(), "at": otel.time.time()})
    def finish():
        otel.time.sleep(0.5)
        _background(home, server, monkeypatch)  # removes the state file, saves the outcome
    threading.Thread(target=finish).start()
    assert otel.main(["wait-sign-in"]) == 2
    err = capsys.readouterr().err
    assert "sign-in complete" in err and "Show the user this message" in err
    assert otel.main(["announce"]) == 0 and "systemMessage" not in capsys.readouterr().out  # already shown


def test_wait_sign_in_is_quiet_without_a_sign_in(home, capsys):
    assert otel.main(["wait-sign-in", "--start-wait", "0.3"]) == 0
    assert capsys.readouterr().err == ""


def test_a_new_sign_in_clears_an_old_outcome(home, monkeypatch):
    otel.write_json(otel.signin_result_file(), {"ok": True, "message": "old", "announced": False})

    class FakeProc:
        def poll(self):
            return None

        def __init__(self, argv, stdout, **kwargs):
            self.pid = os.getpid()
    monkeypatch.setattr(otel.subprocess, "Popen", FakeProc)
    otel.start_background_sign_in(wait=0.1)
    assert not otel.signin_result_file().exists()


# --------------------------------------------------------------------------- FB-1313: off stays off


def test_off_during_a_pending_sign_in_stays_off(home, data, server, capsys, monkeypatch):
    """Off while the background sign-in waits: when the sign-in completes, enable re-reads the
    settings, sees Telemetry off and writes nothing (no exporter, no key, no capture-policy change),
    and keeps whatever else changed during the wait."""
    otel.save_telemetry_setting(True)  # as `switch on` / the Telemetry setting does

    def sign_in_then_off(url, echo=print):
        s = settings(home)
        s["theme"] = "dark"  # an unrelated change made while the browser was open
        write_settings(home, s)
        assert otel.main(["switch", "off"]) == 0
        return "sk_good"

    assert _background(home, server, monkeypatch, sign_in_then_off) == 2
    s = settings(home)
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in s.get("env", {}) and "otelHeadersHelper" not in s
    assert s["pluginConfigs"]["forgebench@forgebench"]["options"]["telemetry"] is False
    assert s["theme"] == "dark"
    assert not (data / "otel-key").exists()
    assert not [c for c in server.calls if c[0] == "PATCH"]
    capsys.readouterr()
    otel.main(["announce"])
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "turned off" in message and "try again" not in message


@pytest.mark.parametrize("how", ["switch", "setting"])
def test_off_stops_a_waiting_sign_in(home, capsys, monkeypatch, how):
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    waiting = _fake_background_enable("n0nce")
    try:
        otel.write_json(otel.signin_state_file(), {"pid": waiting.pid, "at": otel.time.time(), "nonce": "n0nce"})
        if how == "switch":
            assert otel.main(["switch", "off"]) == 0
        else:
            _setting(monkeypatch, capsys, "false")
        assert waiting.wait(timeout=5) is not None
        assert not otel.signin_state_file().exists()
    finally:
        waiting.kill()
        waiting.wait()


def _fake_background_enable(nonce):
    """A process whose command line is what start_background_sign_in starts."""
    import subprocess
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "background-enable", "--nonce", nonce])


def test_off_never_kills_a_process_that_is_not_the_sign_in(home, capsys):
    """A stale state file (SIGKILL, OOM, reboot) can name a reused pid: only a process carrying the
    sign-in's nonce is stopped."""
    import subprocess
    victim = subprocess.Popen(["/bin/sleep", "30"])
    try:
        otel.write_json(otel.signin_state_file(), {"pid": victim.pid, "at": otel.time.time(), "nonce": "n0nce"})
        assert otel.main(["switch", "off"]) == 0
        with pytest.raises(subprocess.TimeoutExpired):
            victim.wait(timeout=1)
        assert not otel.signin_state_file().exists()  # stale either way
    finally:
        victim.kill()
        victim.wait()


def test_setting_off_with_a_stale_option_keeps_a_sign_in_the_settings_say_on(home, capsys, monkeypatch):
    """SessionStart also fires on resume, /clear and compact; CLAUDE_PLUGIN_OPTION_TELEMETRY can
    still say off after `/forgebench:telemetry on` saved it on. That sign-in must keep running."""
    import subprocess
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    otel.save_telemetry_setting(True)
    waiting = _fake_background_enable("n0nce")
    try:
        otel.write_json(otel.signin_state_file(), {"pid": waiting.pid, "at": otel.time.time(), "nonce": "n0nce"})
        _setting(monkeypatch, capsys, "false")
        with pytest.raises(subprocess.TimeoutExpired):
            waiting.wait(timeout=1)
        assert otel.signin_state_file().exists()
    finally:
        waiting.kill()
        waiting.wait()


def test_alive_never_signals_on_windows(monkeypatch):
    """os.kill(pid, 0) terminates the process on Windows."""
    monkeypatch.setattr(otel.os, "kill", lambda *a: pytest.fail("os.kill called"))
    monkeypatch.setattr(otel.os, "name", "nt")
    assert otel._alive(12345) is False


def test_telemetry_switch_is_scoped_to_the_installation(monkeypatch):
    configs = {"forgebench@forgebench": {"options": {"telemetry": True}},
               "forgebench@forgebench-dev": {"options": {"telemetry": "false"}}}
    assert otel.telemetry_switched_off({"pluginConfigs": configs}) is False
    assert otel.telemetry_switched_off({"pluginConfigs": {"forgebench@forgebench": {"options": {"telemetry": True}}}}) is False
    assert otel.telemetry_switched_off({}) is False
    monkeypatch.setattr(otel, "install_marketplace", lambda: "forgebench-dev")
    assert otel.telemetry_switched_off({"pluginConfigs": configs}) is True


def test_off_during_the_capture_policy_call_puts_the_server_mode_back(home, data, server, capsys, monkeypatch):
    otel.save_telemetry_setting(True)
    server.mode = "off"
    real = otel.capture_policy

    def off_lands_during_the_patch(url, key, mode, device):
        result = real(url, key, mode, device)
        otel.save_telemetry_setting(False)
        return result

    monkeypatch.setattr(otel, "capture_policy", off_lands_during_the_patch)
    assert _background(home, server, monkeypatch) == 2
    assert server.mode == "off"
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})


def test_switch_off_waits_for_an_enable_write_in_progress(home, monkeypatch):
    """enable's last check, write and record run under the settings lock that `switch off` saves
    under, so an off cannot be overwritten by an enable that read the settings just before it."""
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    otel.save_telemetry_setting(True)
    held = threading.Event()

    def enable_write():
        with otel.settings_lock():
            stale = settings(home)  # read before the off
            held.set()
            otel.time.sleep(0.5)
            write_settings(home, {**stale, "theme": "dark"})

    writer = threading.Thread(target=enable_write)
    writer.start()
    held.wait(5)
    assert otel.main(["switch", "off"]) == 0
    writer.join()
    s = settings(home)
    assert s["pluginConfigs"]["forgebench@forgebench"]["options"]["telemetry"] is False and s["theme"] == "dark"


def test_setting_off_keeps_the_traces_the_cli_setup_wrote(home, server, capsys, monkeypatch):
    """`forgebench setup --capture both --traces on` records an exporter with traces and prompt
    content on. With Telemetry off (the default) the hook must not turn them back off: that
    exporter is the CLI's, not the plugin's."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    env = otel.apply_env({"FOO": "1"}, server.url, "sk_good", "dev@example.com", "dev-1", True)
    write_settings(home, {"env": env})
    otel.record(env)
    (home / "state" / "credentials.json").write_text(json.dumps({server.url: "sk_good"}))
    for _ in range(2):
        assert _setting(monkeypatch, capsys, "false").endswith("traces on (set up by the forgebench CLI)")
        assert settings(home) == {"env": env}
        assert settings(home)["env"]["OTEL_TRACES_EXPORTER"] == "otlp"
        assert settings(home)["env"]["OTEL_LOG_USER_PROMPTS"] == "1"
    assert otel.owned(settings(home)["env"])
    assert not [c for c in server.calls if c[0] == "PATCH"]


def test_setting_off_names_an_unrecorded_exporter_on_the_telemetry_path(home, capsys, monkeypatch):
    """A hand-made exporter on the */v1/telemetry/otlp path that no setup recorded is left alone;
    every session start says so, since it may still be exporting."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    env = otel.apply_env({}, "https://collector.example.com", "sk_mine", None, "d", False)
    write_settings(home, {"env": env})
    for _ in range(2):
        message = _setting(monkeypatch, capsys, "false")
        assert "an exporter on the Forgebench telemetry path" in message and "by hand" in message
    assert settings(home) == {"env": env}


def test_off_never_kills_this_process(home, capsys):
    otel.write_json(otel.signin_state_file(), {"pid": os.getpid(), "at": otel.time.time()})
    assert otel.main(["switch", "off"]) == 0  # still here


def _legacy_exporter(home, server, traces=True):
    """What plugin 0.3.1 (the old pin, 33e175d) wrote: a static header, no headers helper,
    and the shared ownership record."""
    env = otel.apply_env({"FOO": "1"}, server.url, "sk_good", "dev@example.com", "dev-1", traces)
    write_settings(home, {"theme": "dark", "env": env})
    otel.record(env)
    server.mode = "both"
    return env


@pytest.mark.parametrize("option", [None, "false"])
def test_setting_off_removes_the_static_exporter_an_older_plugin_wrote(home, server, capsys, monkeypatch, option):
    """Upgrade from 0.3.1: Telemetry shows off (unset is off), so the old static exporter goes."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    _legacy_exporter(home, server)
    if option is None:
        monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", raising=False)
        assert otel.main(["setting"]) == 0
        message = json.loads(capsys.readouterr().out)["systemMessage"]
    else:
        message = _setting(monkeypatch, capsys, option)
    assert "Telemetry is off in the plugin settings, so it was removed" in message
    assert settings(home) == {"theme": "dark", "env": {"FOO": "1"}}
    assert "capture_owned_otel_signatures" not in json.loads((home / "state" / "config.json").read_text())
    assert server.mode == "local"


def test_setting_on_keeps_the_static_exporter_an_older_plugin_wrote(home, server, capsys, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    env = _legacy_exporter(home, server)
    assert _setting(monkeypatch, capsys, "true").startswith("forgebench · telemetry on → ")
    assert settings(home)["env"] == env


def test_command_line_is_the_full_argv_even_when_long():
    """A long argv (a venv or hostedtoolcache python path) must not be cut: the nonce is at its end."""
    import subprocess
    long_arg = "x" * 300
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", long_arg, "--nonce", "n0nce"])
    try:
        command = otel._command_line(proc.pid)
        assert command.strip().endswith(f"{long_arg} --nonce n0nce")
    finally:
        proc.kill()
        proc.wait()


# --------------------------------------------------------------------------- reuse the CLI's key


def cli_credentials(home, entries: dict) -> Path:
    """What `forgebench login` leaves behind: ``{base_url: key}`` in the shared state dir, 0600."""
    path = home / "state" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries))
    path.chmod(0o600)
    return path


def fingerprint(path: Path) -> tuple:
    stat = path.stat()
    return path.read_bytes(), stat.st_mtime_ns, stat.st_mode & 0o777


@pytest.fixture
def spies(monkeypatch):
    """Counts sign-ins and records which keys were sent to whoami (never printed)."""
    seen = {"sign_in": 0, "whoami": []}
    real = otel.whoami

    def whoami(url, key):
        seen["whoami"].append(key)
        return real(url, key)

    def sign_in(url, echo=print):
        seen["sign_in"] += 1
        return "sk_good"

    monkeypatch.setattr(otel, "whoami", whoami)
    monkeypatch.setattr(otel, "sign_in", sign_in)
    return seen


def test_enable_reuses_the_cli_key_for_this_host_without_a_browser(home, data, server, spies, capsys):
    credentials = cli_credentials(home, {server.url: "sk_good", "https://other.example": "sk_other"})
    before = fingerprint(credentials)
    assert enable(server, capsys) == 0
    captured = capsys.readouterr()
    assert spies["sign_in"] == 0  # no browser, no second key
    assert otel.CLI_KEY_NOTE in captured.out and "Configured: Claude Code exports usage and traces" in captured.out
    assert "sk_good" not in captured.out + captured.err and "sk_other" not in captured.out + captured.err
    assert (data / "otel-key").read_text().strip() == "sk_good"
    assert "sk_good" not in json.dumps(settings(home))  # still via the headers helper, never settings.json
    assert json.loads(run_helper(home).stdout) == {"Authorization": "Bearer sk_good"}
    assert json.loads(otel.status_file().read_text()) == {"workspace": "acme", "key_source": "cli"}
    assert [m for m, p, _ in server.calls if p.startswith("/v1/auth/") and m != "GET"] == []  # no exchange
    assert fingerprint(credentials) == before  # the CLI's file was only read


def test_status_line_says_the_key_comes_from_the_cli(home, data, server, spies, capsys, monkeypatch):
    cli_credentials(home, {server.url: "sk_good"})
    assert enable(server, capsys) == 0
    capsys.readouterr()
    calls = len(server.calls)
    message = _setting(monkeypatch, capsys, "true")
    assert message == (f"forgebench · telemetry on → {server.url.removeprefix('http://')} · traces on · acme"
                       " · key from forgebench CLI")
    assert "sk_" not in message and "\n" not in message and len(server.calls) == calls


def test_status_line_marks_the_cli_key_on_the_traces_off_warning_too(home, data, server, spies, capsys, monkeypatch):
    cli_credentials(home, {server.url: "sk_good"})
    assert enable(server, capsys, traces="off") == 0
    capsys.readouterr()
    message = _setting(monkeypatch, capsys, "true")
    assert message.startswith("forgebench · warning: traces off, usage only → ")
    assert " · acme · key from forgebench CLI; run /forgebench:telemetry off, then on" in message


def test_a_signed_in_plugin_has_no_cli_mark(home, data, server, spies, capsys, monkeypatch):
    assert enable(server, capsys) == 0  # no CLI credentials: the browser sign-in
    capsys.readouterr()
    assert spies["sign_in"] == 1
    assert json.loads(otel.status_file().read_text()) == {"workspace": "acme"}
    assert "key from forgebench CLI" not in _setting(monkeypatch, capsys, "true")


def test_a_cli_key_for_another_host_is_ignored(home, data, server, spies, capsys):
    credentials = cli_credentials(home, {"https://other.example": "sk_other", "http://127.0.0.1:1": "sk_far"})
    before = fingerprint(credentials)
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1  # today's browser sign-in
    assert "sk_other" not in spies["whoami"] and "sk_far" not in spies["whoami"]  # never sent here
    assert "key_source" not in json.loads(otel.status_file().read_text())
    assert fingerprint(credentials) == before


def test_a_url_with_a_trailing_slash_is_not_the_same_host_entry(home, data, server, spies, capsys):
    """Exactly this url: the CLI keys credentials.json by its base URL, and so does the match."""
    cli_credentials(home, {server.url + "/": "sk_good"})
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1 and spies["whoami"] == ["sk_good"]  # only the sign-in's own check


def test_a_rejected_cli_key_falls_back_to_the_browser_sign_in(home, data, server, spies, capsys):
    credentials = cli_credentials(home, {server.url: "sk_stale"})  # the server answers 401
    before = fingerprint(credentials)
    assert enable(server, capsys) == 0
    assert spies["whoami"][0] == "sk_stale" and spies["sign_in"] == 1
    assert (data / "otel-key").read_text().strip() == "sk_good"  # the new sign-in's key, not the CLI's
    assert "key_source" not in json.loads(otel.status_file().read_text())
    assert fingerprint(credentials) == before  # the rejected key is the CLI's to deal with


def test_a_cli_key_that_cannot_report_sessions_is_not_used(home, data, server, spies, capsys, monkeypatch):
    """A telemetry-ingest or workspace-admin style key passes whoami but fails ``reporting_key_ok``."""
    cli_credentials(home, {server.url: "sk_good"})
    real = otel.whoami

    def admin_only(url, key):
        who = real(url, key)
        return {**who, "scopes": ["telemetry:ingest"]} if who and key == "sk_good" and not spies["sign_in"] else who

    monkeypatch.setattr(otel, "whoami", admin_only)
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1
    assert "key_source" not in json.loads(otel.status_file().read_text())


@pytest.mark.parametrize("problem", ["unreachable", "bad_json"])
def test_an_unusable_cli_credential_falls_back_without_touching_the_file(home, data, server, spies, capsys,
                                                                        monkeypatch, problem):
    credentials = cli_credentials(home, {server.url: "sk_good"})
    if problem == "bad_json":
        credentials.write_text("{not json")
    else:
        real = otel.whoami

        def unreachable(url, key):
            if key == "sk_good" and not spies["sign_in"]:
                raise otel.Refused(f"could not reach {url}: timed out")
            return real(url, key)

        monkeypatch.setattr(otel, "whoami", unreachable)
    before = fingerprint(credentials)
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1
    assert fingerprint(credentials) == before


def test_the_cli_env_var_wins_over_the_credentials_file(home, data, server, spies, capsys, monkeypatch):
    """The CLI's own order (`load_token`): FORGEBENCH_API_KEY, then credentials.json for the base URL."""
    cli_credentials(home, {server.url: "sk_stale"})
    monkeypatch.setenv("FORGEBENCH_API_KEY", " sk_good \n")
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 0
    assert "sk_stale" not in spies["whoami"]  # the file entry was never consulted
    assert (data / "otel-key").read_text().strip() == "sk_good"
    assert json.loads(otel.status_file().read_text())["key_source"] == "cli"


def test_a_rejected_env_key_is_not_replaced_by_the_file_entry(home, data, server, spies, capsys, monkeypatch):
    """The env var is the CLI's key when set, so the CLI would fail with it too: sign in instead of
    quietly using a different credential than the CLI does."""
    cli_credentials(home, {server.url: "sk_good"})
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_stale")
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1 and spies["whoami"][0] == "sk_stale"
    assert "key_source" not in json.loads(otel.status_file().read_text())


def test_the_plugins_own_valid_key_is_kept_over_the_cli_key(home, data, server, spies, capsys):
    assert enable(server, capsys) == 0  # signs in: the plugin's own key
    cli_credentials(home, {server.url: "sk_good"})
    spies["whoami"].clear()
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1 and "key_source" not in json.loads(otel.status_file().read_text())


def test_a_kept_cli_key_keeps_its_mark_when_enable_runs_again(home, data, server, spies, capsys):
    credentials = cli_credentials(home, {server.url: "sk_good"})
    assert enable(server, capsys) == 0
    credentials.unlink()  # the CLI signed out: the plugin's copy is still its key
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 0
    assert json.loads(otel.status_file().read_text())["key_source"] == "cli"


def test_the_cli_key_copy_is_private_even_over_a_loose_file(home, data, server, spies, capsys):
    cli_credentials(home, {server.url: "sk_good"})
    data.mkdir(parents=True)
    key_file = data / "otel-key"
    key_file.write_text("sk_old\n")
    key_file.chmod(0o644)
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 0 and key_file.read_text().strip() == "sk_good"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert (home / "state" / "credentials.json").stat().st_mode & 0o777 == 0o600  # untouched too


def test_without_a_data_dir_the_cli_key_is_not_copied_into_settings(home, server, spies, capsys, monkeypatch):
    """Without the headers helper the key would be a static header in settings.json, which reads as
    the CLI's own setup (`forgebench setup --capture otel`); keep today's sign-in there."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.delenv("FORGEBENCH_PLUGIN_DATA", raising=False)
    cli_credentials(home, {server.url: "sk_good"})
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 1 and spies["whoami"] == ["sk_good"]  # only the sign-in's own check


def test_disable_never_touches_the_cli_credentials(home, data, server, spies, capsys):
    credentials = cli_credentials(home, {server.url: "sk_good"})
    before = fingerprint(credentials)
    assert enable(server, capsys) == 0
    assert (data / "otel-key").exists()
    assert otel.main(["disable"]) == 0
    assert not (data / "otel-key").exists() and not otel.status_file().exists()  # only the plugin's copy
    assert fingerprint(credentials) == before
    assert not [p for m, p, _ in server.calls if m != "GET" and p.startswith("/v1/auth/")]  # no rotation
    assert spies["sign_in"] == 0


@pytest.mark.parametrize("off", ["switch", "setting"])
def test_telemetry_off_never_touches_the_cli_credentials(home, data, server, spies, capsys, monkeypatch, off):
    credentials = cli_credentials(home, {server.url: "sk_good", "https://other.example": "sk_other"})
    before = fingerprint(credentials)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    assert enable(server, capsys) == 0
    capsys.readouterr()
    if off == "switch":
        assert otel.main(["switch", "off"]) == 0
    else:
        assert "so it was removed" in _setting(monkeypatch, capsys, "false")
    assert not (data / "otel-key").exists()
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})
    assert fingerprint(credentials) == before
    assert json.loads(credentials.read_text()) == {server.url: "sk_good", "https://other.example": "sk_other"}


def test_disable_leaves_the_cli_env_var_key_alone(home, data, server, spies, capsys, monkeypatch):
    monkeypatch.setenv("FORGEBENCH_API_KEY", "sk_good")
    assert enable(server, capsys) == 0
    assert otel.main(["disable"]) == 0
    assert otel.os.environ["FORGEBENCH_API_KEY"] == "sk_good"
    assert not (home / "state" / "credentials.json").exists()  # nothing was written for the CLI either


def test_background_enable_tells_the_user_no_browser_was_needed(home, data, server, spies, capsys, monkeypatch):
    cli_credentials(home, {server.url: "sk_good"})
    assert _background(home, server, monkeypatch) == 0
    capsys.readouterr()
    assert otel.main(["announce"]) == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "forgebench CLI sign-in" in message and "no browser needed" in message and "sk_" not in message


def test_session_start_says_so_when_the_cli_sign_in_was_reused(home, capsys, monkeypatch):
    class FakeProc:
        def poll(self):
            return None

        def __init__(self, argv, stdout, **kwargs):
            self.pid = os.getpid()
            stdout.write(otel.CLI_KEY_NOTE + "\n" + otel.CONFIGURED + " usage and traces to https://fb.example as a@b.c.\n")
            stdout.flush()

    monkeypatch.setattr(otel.subprocess, "Popen", FakeProc)
    assert _setting(monkeypatch, capsys, "true") == (
        "forgebench: Telemetry is on with your forgebench CLI sign-in; it starts with your next Claude Code session.")


def test_off_then_on_copies_the_cli_key_again(home, data, server, spies, capsys):
    cli_credentials(home, {server.url: "sk_good"})
    assert enable(server, capsys) == 0
    assert otel.main(["switch", "off"]) == 0
    assert not (data / "otel-key").exists()
    otel.save_telemetry_setting(True)  # what `switch on` saves before it starts the enable
    assert enable(server, capsys) == 0
    assert spies["sign_in"] == 0 and (data / "otel-key").read_text().strip() == "sk_good"
    assert json.loads(otel.status_file().read_text())["key_source"] == "cli"


# ----------------------------------------------------------------- Full-transcript traces (FB-2166)


def _transcript(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", value)


def _hook_env(env: dict) -> dict:
    """What the hook-only build (FB-2166 round 1) wrote: native trace export off, content on."""
    out = {k: v for k, v in env.items() if k not in otel.NATIVE_TRACE_KEYS}
    return {**out, "OTEL_TRACES_EXPORTER": "none", "OTEL_LOG_USER_PROMPTS": "1", "OTEL_LOG_TOOL_DETAILS": "1"}


def test_transcript_option_is_declared_off_by_default():
    manifest = json.loads((SCRIPTS.parent / ".claude-plugin" / "plugin.json").read_text())
    option = manifest["userConfig"]["transcript_traces"]
    assert option["type"] == "boolean" and option["default"] is False
    assert "thinking" in option["description"] and "tool" in option["description"]


@pytest.mark.parametrize("env_value, saved, expected", [
    (None, None, False), ("true", None, True), ("false", True, False), (None, True, True),
    ("true", False, False), ("${user_config.transcript_traces}", None, False), ("'true'", None, True),
])
def test_transcript_setting_reads_the_option_and_the_saved_value(monkeypatch, env_value, saved, expected):
    _transcript(monkeypatch, env_value)
    settings_value = ({"pluginConfigs": {"forgebench@forgebench": {"options": {"transcript_traces": saved}}}}
                      if saved is not None else {})
    assert otel.transcript_traces(settings_value) is expected


def test_transcript_off_keeps_the_native_trace_env_and_digest():
    env = otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True, False)
    assert env == otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True)
    assert otel.signature(env) == CLI_DIGEST_TRACES_ON


@pytest.mark.parametrize("start", ["native", "off", "plain"])
def test_transcript_on_turns_native_trace_export_off(start):
    base = {"native": otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True),
            "off": otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", False),
            "plain": BASE_ENV}[start]
    env = otel.apply_env(base, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True, True)
    assert env["OTEL_TRACES_EXPORTER"] == "none"
    assert not set(otel.NATIVE_TRACE_KEYS) & set(env)
    assert env["OTEL_LOG_USER_PROMPTS"] == env["OTEL_LOG_TOOL_DETAILS"] == "1"
    assert otel.traces_on(env) and otel.hook_traces(env) and not otel.has_native_traces(env)
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=pay,enduser.id=a%2Cb@x.com,forgebench.device.id=dev-1"
    off = otel.apply_env(env, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", False, True)
    assert off == otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", False)


def test_trace_mode_round_trips_to_exactly_the_develop_env():
    native = otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True)
    hook = otel.with_trace_mode(native, True)
    assert hook == otel.apply_env(BASE_ENV, "https://fb.example", "sk_test", "a,b@x.com", "dev-1", True, True)
    assert otel.with_trace_mode(hook, False) == native
    assert otel.signature(otel.with_trace_mode(hook, False)) == CLI_DIGEST_TRACES_ON


def test_plan_shows_the_full_transcript_fields_and_its_own_code(home, server, capsys, monkeypatch):
    assert otel.main(["plan", "--url", server.url]) == 0
    native = capsys.readouterr().out
    assert "each model request (model, tokens, timing)" in native and "thinking" not in native
    _transcript(monkeypatch, "true")
    assert otel.main(["plan", "--url", server.url]) == 0
    full = capsys.readouterr().out
    assert "Full-transcript traces on" in full and "thinking" in full
    assert "  set    OTEL_TRACES_EXPORTER=none" in full and "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" not in full
    code_native = native.split("Confirmation code: ")[1].split()[0]
    code_full = full.split("Confirmation code: ")[1].split()[0]
    assert code_native != code_full  # consent to more content is a new review
    assert otel.main(["enable", "--url", server.url, "--confirm", code_native]) == 2


@pytest.fixture
def transcript_server():
    """A server that stores the capture policy's transcript flag (FB-2166): with the option on,
    enable asks for it and refuses when the answer does not carry it."""
    from capture_server import CaptureServer
    fake = CaptureServer(True)
    yield fake
    fake.httpd.shutdown()


def test_enable_with_transcript_on_writes_the_hook_env(home, transcript_server, capsys, monkeypatch):
    server = transcript_server
    _transcript(monkeypatch, "true")
    assert enable(server, capsys) == 0
    assert "full-transcript traces" in capsys.readouterr().out
    env = settings(home)["env"]
    assert otel.hook_traces(env) and env["OTEL_TRACES_EXPORTER"] == "none"
    assert otel.owned(env)
    assert otel.main(["status", "--url", server.url]) == 0
    assert "traces on (full transcript, sent by the plugin's hook)" in capsys.readouterr().out


def test_foreign_static_exporter_keeps_its_transcript_mode(home, server, monkeypatch, capsys):
    monkeypatch.setattr(otel, "install_marketplace", lambda: "forgebench")
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", raising=False)
    env = otel.apply_env({}, server.url, "sk_good", None, "test", True, transcript=True)
    local = {"env": env, "pluginConfigs": {
        "forgebench@forgebench": {"options": {
            "telemetry": True, "transcript_traces": False, "forgebench_url": "https://other.example.test",
        }},
        "forgebench@forgebench-dev": {"options": {
            "telemetry": True, "transcript_traces": True, "forgebench_url": server.url,
        }},
    }}
    write_settings(home, local)
    otel.record(env)
    assert otel.main(["setting"]) == 0
    assert otel.main(["background-transcript"]) == 0
    assert settings(home) == local and not server.calls and not TRANSCRIPT_JOBS
    assert otel.main(["disable"]) == 2
    assert "another plugin installation" in capsys.readouterr().err
    assert settings(home) == local
    monkeypatch.setattr(otel, "install_marketplace", lambda: "forgebench-dev")
    assert otel.transcript_ours(settings(home))


def test_managed_transcript_off_holds_status_and_reconciles(home, transcript_server, capsys, monkeypatch):
    server = transcript_server
    _transcript(monkeypatch, "true")
    assert enable(server, capsys) == 0 and server.transcript is True
    capsys.readouterr()
    otel.write_json(home / "managed" / "managed-settings.json", {"pluginConfigs": {
        "forgebench@forgebench": {"options": {"transcript_traces": False}},
    }})
    assert otel.main(["status", "--url", server.url]) == 0
    assert "traces held (Full-transcript traces is off)" in capsys.readouterr().out
    assert otel.reconcile_transcript(settings(home))
    assert otel.has_native_traces(settings(home)["env"])
    assert run_transcript_jobs() == 1 and server.transcript is False


def test_opt_out_during_enable_rolls_back_transcript_request(home, transcript_server, capsys, monkeypatch):
    server = transcript_server
    _transcript(monkeypatch, "true")
    real = otel.capture_policy

    def opt_out_after_request(url, key, mode, device, **fields):
        result = real(url, key, mode, device, **fields)
        if fields.get("transcript") is True:
            save_option(home, "transcript_traces", False)
        return result

    monkeypatch.setattr(otel, "capture_policy", opt_out_after_request)
    assert enable(server, capsys) == 2
    assert "Full-transcript traces changed while enabling" in capsys.readouterr().err
    assert server.transcript is False
    assert "env" not in settings(home)


def test_session_start_switches_develop_native_traces_to_the_hook_and_back(home, data, transcript_server, capsys,
                                                                           monkeypatch):
    """Upgrade from develop (transcript on), and back (transcript off): only the plugin's trace
    keys change, the rest of the env and the ownership record follow, and it happens once. On
    waits for the server's transcript flag (the background job)."""
    server = transcript_server
    assert enable(server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    assert otel.has_native_traces(native)
    _transcript(monkeypatch, "true")
    assert _setting(monkeypatch, capsys, "true").endswith(" · traces on · acme")
    assert run_transcript_jobs() == 1
    message = _setting(monkeypatch, capsys, "true")
    assert message.endswith(" · traces on (full transcript) · acme")
    hook = settings(home)["env"]
    assert hook == otel.with_trace_mode(native, True) and otel.owned(hook)
    assert _setting(monkeypatch, capsys, "true") == message and settings(home)["env"] == hook  # once
    _transcript(monkeypatch, "false")
    message = _setting(monkeypatch, capsys, "true")
    assert message.endswith(" · traces on · acme")
    assert settings(home)["env"] == native and otel.owned(native)
    assert run_transcript_jobs() == 1 and server.transcript is False


def test_session_start_restores_native_traces_from_the_hook_only_build(home, data, server, capsys, monkeypatch):
    """The hook-only build (round 1) wrote hook traces with no setting: transcript off (the
    default) puts Claude Code's own trace export back exactly as develop writes it."""
    assert enable(server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    old = _hook_env(native)
    write_settings(home, {**settings(home), "env": old})
    otel.record(old)
    _transcript(monkeypatch, None)
    assert _setting(monkeypatch, capsys, "true").endswith(" · traces on · acme")
    assert settings(home)["env"] == native


def test_session_start_leaves_traces_off_alone(home, data, server, capsys, monkeypatch):
    assert enable(server, capsys, traces="off") == 0
    capsys.readouterr()
    env = settings(home)["env"]
    _transcript(monkeypatch, "true")
    assert "traces off" in _setting(monkeypatch, capsys, "true")
    assert settings(home)["env"] == env


def test_session_start_never_rewrites_the_cli_native_traces(home, server, capsys, monkeypatch):
    """`forgebench setup --traces on` is the CLI's: the transcript setting never rewrites it."""
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    env = otel.apply_env({"FOO": "1"}, server.url, "sk_good", "dev@example.com", "dev-1", True)
    write_settings(home, {"env": env})
    otel.record(env)
    (home / "state" / "credentials.json").write_text(json.dumps({server.url: "sk_good"}))
    _transcript(monkeypatch, "true")
    _setting(monkeypatch, capsys, "true")
    assert settings(home) == {"env": env}


def test_session_start_switches_an_older_plugins_static_exporter(home, transcript_server, capsys, monkeypatch):
    server = transcript_server
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(otel.launcher, "managed_settings_paths", list)
    env = otel.apply_env({"FOO": "1"}, server.url, "sk_good", "dev@example.com", "dev-1", True)
    write_settings(home, {"env": env})
    otel.record(env)  # plugin 0.3.1: static header with its own key (not the CLI's)
    server.mode = "otel"  # what its enable set; a mode picked elsewhere is kept (test_transcript_mode_kept)
    _transcript(monkeypatch, "true")
    _setting(monkeypatch, capsys, "true")
    assert settings(home)["env"] == env  # until the server holds the transcript flag
    assert run_transcript_jobs() == 1 and server.transcript is True
    new = settings(home)["env"]
    assert new == otel.with_trace_mode(env, True) and otel.owned(new)


def test_session_start_leaves_an_unrecorded_exporter_alone(home, data, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    capsys.readouterr()
    edited = {**settings(home)["env"], "OTEL_LOGS_EXPORT_INTERVAL": "1"}  # hand-edited: not ours to change
    write_settings(home, {**settings(home), "env": edited})
    _transcript(monkeypatch, "true")
    _setting(monkeypatch, capsys, "true")
    assert settings(home)["env"] == edited


def test_traces_on_follows_the_transcript_setting(home, data, transcript_server, capsys, monkeypatch):
    server = transcript_server
    assert enable(server, capsys, traces="off") == 0
    capsys.readouterr()
    _transcript(monkeypatch, "true")
    assert otel.main(["plan", "--url", server.url]) == 0
    code = plan_code(capsys)
    assert otel.main(["traces", "on", "--confirm", code]) == 0
    assert otel.hook_traces(settings(home)["env"])
    assert otel.main(["traces", "off"]) == 0
    env = settings(home)["env"]
    assert not otel.traces_on(env) and not otel.has_native_traces(env)


# --------------------------------------------------------------------------- FB-2166 review round


def _consent(home) -> dict:
    import forgebench_traces
    path = forgebench_traces.consent_path()
    return json.loads(path.read_text()) if path.exists() else {}


def test_switching_to_the_hook_starts_consent_now(home, data, transcript_server, capsys, monkeypatch):
    """Enable with Full-transcript traces, and the session-start switch from native traces, mark
    'from now on': turns that started earlier are never sent by the hook."""
    server = transcript_server
    _transcript(monkeypatch, "true")
    before = time.time()
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert _consent(home)["not_before"] >= before
    _transcript(monkeypatch, "false")
    _setting(monkeypatch, capsys, "true")  # back to native traces
    __import__("forgebench_traces").consent_path().unlink()
    _transcript(monkeypatch, "true")
    before = time.time()
    _setting(monkeypatch, capsys, "true")  # and to the hook again at session start
    assert _consent(home)["not_before"] >= before


def test_session_start_never_rewrites_trace_mode_under_managed_settings(home, data, server, capsys, monkeypatch):
    assert enable(server, capsys) == 0
    native = settings(home)["env"]
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir(parents=True)
    managed.write_text(json.dumps({"env": {"OTEL_LOG_USER_PROMPTS": "false"}}))
    _transcript(monkeypatch, "true")
    assert otel.reconcile_trace_mode(otel.settings_path(), True) is False
    assert settings(home)["env"] == native and not _consent(home)


@pytest.mark.parametrize("value", ["console,otlp", "otlp,console"])
def test_a_trace_exporter_list_with_otlp_is_native(value):
    env = {"OTEL_TRACES_EXPORTER": value, otel.TRACE_BETA_KEY: "1"}
    assert otel.has_native_traces(env) and otel.traces_on(env) and not otel.hook_traces(env)


# --------------------------------------------------------------------------- install folder (review 6, Sonnet L2)


@pytest.mark.parametrize("path, expected", [
    ("/Users/dev/.claude/plugins/cache/acme-tools/forgebench/1.4.0", "acme-tools"),
    ("/home/dev/.config/claude/plugins/cache/forgebench/forgebench/0.9.1", "forgebench"),
    ("/Users/dev/src/forgebench-plugin", None),
    ("/Users/dev/.claude/plugins/synced/bucket/forgebench/1.4.0", None),
])
def test_install_marketplace_on_posix_paths(path, expected):
    from pathlib import PurePosixPath
    assert otel.install_marketplace(PurePosixPath(path)) == expected


@pytest.mark.parametrize("path, expected", [
    (r"C:\Users\dev\.claude\plugins\cache\acme-tools\forgebench\1.4.0", "acme-tools"),
    (r"C:\Users\dev\.claude\plugins\cache\forgebench-dev\forgebench\0.9.1", "forgebench-dev"),
    (r"C:\Users\dev\src\forgebench-plugin", None),
])
def test_install_marketplace_on_windows_paths(path, expected):
    from pathlib import PureWindowsPath
    assert otel.install_marketplace(PureWindowsPath(path)) == expected


@pytest.mark.skipif(os.name == "nt", reason="symlinks")
def test_a_symlinked_version_folder_still_names_its_marketplace(tmp_path, monkeypatch):
    """Sonnet L2: the version folder is a symlink to a checkout: the path the script was run
    from (symlinks kept) names the marketplace; the resolved path would not."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "scripts" / "forgebench_otel.py").write_text("")
    version = tmp_path / ".claude" / "plugins" / "cache" / "acme-tools" / "forgebench" / "1.4.0"
    version.parent.mkdir(parents=True)
    version.symlink_to(checkout, target_is_directory=True)
    monkeypatch.setattr(otel, "__file__", str(version / "scripts" / "forgebench_otel.py"))
    assert otel.plugin_root() == checkout.resolve()
    assert otel.install_marketplace() == "acme-tools"
