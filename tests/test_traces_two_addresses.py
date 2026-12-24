"""The trace hook with FB-2191's two addresses and FB-2196's TLS (FB-2166).

Sign-in stays on the control plane; the hook sends where Claude Code's telemetry goes (the data
plane), and only while FB-2191's own rules say that address is known and is the exporter's. A hold
sends nothing, deletes nothing and moves no watermark. The "data plane" here is the fake loopback
server, so every request it received can be listed.
"""

from __future__ import annotations

import json
import os
import ssl

import pytest

from test_forgebench_traces import home, no_sleep, payload, server, simple_transcript, traces, write_settings  # noqa: F401

CONTROL = "https://cp.test"


@pytest.fixture(autouse=True)
def _forget_drops():
    yield
    traces.otel.rules.LOST.clear()  # module state the drop of project variables leaves behind
    traces.otel.rules.UNUSED.clear()


def _split(home, server, record=None):
    """The exporter at the data plane (the fake server) and this edition's URL the control plane;
    the CLI's saved profile confirms the plane unless ``record`` says otherwise."""
    write_settings(home, server.url)
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = CONTROL
    state = traces.otel.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    record = {"origin": server.url, "state": "confirmed", "tenant_id": "t-1"} if record is None else record
    (state / "config.json").write_text(json.dumps({"data_planes": {CONTROL: record}}))


def _pin(home, **env):
    (home / "managed").mkdir(exist_ok=True)
    (home / "managed" / "managed-settings.json").write_text(json.dumps({"env": env}))


def test_split_planes_send_to_the_data_plane_as_the_owning_edition(home, server, tmp_path):
    _split(home, server)
    target, scope = traces.gate()
    assert scope == traces.OPEN
    assert target[0] == server.url + traces.otel.OTEL_SUFFIX + traces.TRACES_SUFFIX
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 1
    assert server.requests and server.requests[0]["path"].endswith("/v1/telemetry/otlp/v1/traces")


def test_another_editions_control_plane_is_still_foreign(home, server):
    _split(home, server)
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = "https://other-edition.test"
    assert traces.gate() == (None, traces.FOREIGN)


@pytest.mark.parametrize("record", [
    {"origin": None, "state": "unconfirmed", "pending": "https://plane.corp.test", "previous": ["{url}"]},
    {"origin": "https://plane.corp.test", "state": "confirmed", "previous": ["{url}"]},  # the data moved
])
def test_an_unconfirmed_or_moved_plane_holds_and_changes_nothing(home, server, tmp_path, record):
    _split(home, server, json.loads(json.dumps(record).replace("{url}", server.url)))
    transcript = simple_transcript(tmp_path)
    before = traces.consent_path().read_text()
    assert traces.own_exporter(traces.otel.env_of(traces.read_settings()), traces.read_settings())
    assert traces.hold_reason(traces.read_settings())
    assert traces.gate() == (None, traces.UNKNOWN)
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    assert server.requests == []
    assert traces.consent_path().read_text() == before  # no watermark moved, nothing deleted


def test_the_administrators_pin_of_another_plane_holds(home, server, tmp_path):
    _split(home, server)
    assert traces.gate()[1] == traces.OPEN
    _pin(home, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL="https://pinned.corp.test")
    assert traces.gate() == (None, traces.UNKNOWN)
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 0
    assert server.requests == []
    assert "traces held" in (traces.traces_dir() / "forgebench_traces.log").read_text()


def _held_lines():
    path = traces.traces_dir() / "forgebench_traces.log"
    return path.read_text().count("traces held") if path.exists() else 0


@pytest.mark.parametrize("saved_off", [False, True])
def test_an_unreadable_cli_profile_holds_a_static_exporter_at_the_telemetry_path(home, server, tmp_path, saved_off):
    """Samar Verma (FB-2191, 2026-12-24): whose exporter it is can't be told, so it is held through
    ``hold_reason`` (the held line is logged), not "foreign": nothing sent, deleted or moved, even
    with an option saved off (that may be another edition's)."""
    _split(home, server)
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = "https://other-edition.test"  # can't be told apart
    (traces.otel.state_dir() / "config.json").write_text("{not json")
    settings = traces.read_settings()
    if saved_off:
        settings["pluginConfigs"] = {"forgebench@forgebench": {"options": {"telemetry": False}}}
        (home / "claude" / "settings.json").write_text(json.dumps(settings))
    assert not traces.otel.our_helper(settings)  # a static exporter
    assert traces.hold_reason(settings)
    assert not traces.foreign_exporter(settings)
    transcript = simple_transcript(tmp_path)
    before = traces.consent_path().read_text()
    assert traces.cheap_state() == traces.UNKNOWN
    assert traces.gate() == (None, traces.UNKNOWN)
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    assert traces.hook_main() == 0
    assert server.requests == []
    assert traces.consent_path().read_text() == before  # no watermark moved, nothing deleted
    assert _held_lines() >= 3


def test_an_unreadable_cli_profile_leaves_any_other_address_as_before(home, server):
    """... any other address is not held: unchanged, it never was ours to send to."""
    write_settings(home, "https://otel.example.test")
    settings = traces.read_settings()
    settings["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] = "https://otel.example.test/v1/otlp"
    (home / "claude" / "settings.json").write_text(json.dumps(settings))
    traces.otel.state_dir().mkdir(parents=True, exist_ok=True)
    (traces.otel.state_dir() / "config.json").write_text("{not json")
    settings = traces.read_settings()
    assert traces.owner_unknown(settings) and not traces.owner_held(settings)
    assert traces.gate() == (None, traces.MACHINE)
    assert server.requests == [] and _held_lines() == 0


def test_a_readable_profile_keeps_another_editions_exporter_foreign(home, server):
    _split(home, server)
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = "https://other-edition.test"
    settings = traces.read_settings()
    assert not traces.owner_unknown(settings) and not traces.owner_held(settings)
    assert traces.cheap_state() == traces.FOREIGN and traces.gate() == (None, traces.FOREIGN)
    assert _held_lines() == 0


def test_without_a_plane_nothing_changes(home, server):
    write_settings(home, server.url)
    assert traces.hold_reason(traces.read_settings()) is None
    assert traces.gate()[1] == traces.OPEN


def test_https_posts_verify_with_forgebench_tls(monkeypatch):
    """FB-2196: the trace POSTs use the same TLS context as the plugin's other HTTPS calls."""
    context = ssl.create_default_context()
    monkeypatch.setattr(traces.forgebench_tls, "context", lambda: context)
    opener = traces._opener("https://plane.corp.test/v1/telemetry/otlp/v1/traces")
    handlers = [h for h in opener.handlers if type(h).__name__ == "HTTPSHandler"]
    assert handlers and handlers[0]._context is context
    assert context.verify_mode == ssl.CERT_REQUIRED


def _project(tmp_path, monkeypatch, env):
    project = tmp_path / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(json.dumps({"env": env}))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.chdir(project)


def test_the_full_transcript_switch_is_one_of_fb_2191s_switches():
    """Samar Verma (FB-2191, 2026-12-24): the rule lives in one place, ``rules.SWITCH_ENV``."""
    assert traces.otel.TRANSCRIPT_ENV in traces.otel.rules.SWITCH_ENV
    assert not hasattr(traces.otel, "drop_project_transcript_switch")


@pytest.mark.parametrize("value", ["true", "1", "on"])
def test_a_repository_cannot_switch_full_transcript_traces_on(home, tmp_path, monkeypatch, value):
    _project(tmp_path, monkeypatch, {traces.otel.TRANSCRIPT_ENV: value})
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, value)
    traces.otel.rules.drop_project_env()
    assert traces.otel.TRANSCRIPT_ENV not in os.environ
    assert traces.otel.transcript_traces({}) is False  # nothing saved: off


def test_a_repository_may_switch_them_off_and_the_users_own_value_counts(home, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {traces.otel.TRANSCRIPT_ENV: "false"})
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, "false")
    traces.otel.rules.drop_project_env()
    assert os.environ[traces.otel.TRANSCRIPT_ENV] == "false"
    _project(tmp_path / "b", monkeypatch, {traces.otel.TRANSCRIPT_ENV: "true"})
    (home / "claude").mkdir(exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps({"env": {traces.otel.TRANSCRIPT_ENV: "true"}}))
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, "true")
    traces.otel.rules.drop_project_env()
    assert os.environ[traces.otel.TRANSCRIPT_ENV] == "true"


def test_the_hook_drops_project_variables_first(home, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"FORGEBENCH_STATE_DIR": str(tmp_path / "elsewhere"),
                                     traces.otel.TRANSCRIPT_ENV: "true"})
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, "true")
    monkeypatch.setattr(traces, "hook_main", lambda: 0)
    assert traces.main(["hook"]) == 0
    assert "FORGEBENCH_STATE_DIR" not in os.environ and traces.otel.TRANSCRIPT_ENV not in os.environ
    assert traces.otel.rules.state_lost()


# Review F1: ``rules.drop_project_env`` reads a switch as on after stripping whitespace, then every
# surrounding quote; a value it does not read as on is kept (a repository may switch off). The
# plugin's own readers used ``launcher.unquote``, which also strips the space inside the quotes, so
# '"true "' was kept by the drop and then read as on.
REPOSITORY_VALUES = ['"true "', '" true"', "' true'", '"1 "', '" on "', '"\tyes"', '"enabled\n"', "' TRUE '",
                     "\"'true '\"", '"t "', '" y"',
                     "true", "1", "on", "TRUE", '"true"', "'true'", ' "true" ', "'\"true\"'"]  # dropped


@pytest.mark.parametrize("value", REPOSITORY_VALUES)
@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "CLAUDE_PLUGIN_OPTION_TELEMETRY"])
def test_a_repository_value_the_drop_keeps_never_reads_as_on(home, tmp_path, monkeypatch, name, value):
    _project(tmp_path, monkeypatch, {name: value})
    monkeypatch.setenv(name, value)
    traces.otel.rules.drop_project_env()
    option = name[len("CLAUDE_PLUGIN_OPTION_"):].lower()
    assert traces.option_state(option, {}) == traces.STALE_OFF  # kept as an off, or dropped (default off)
    assert not traces.otel.switch_word_on(os.environ.get(name, ""))
    if name == traces.otel.TRANSCRIPT_ENV:
        assert traces.otel.transcript_traces({}) is False


@pytest.mark.parametrize("value", ['"true "', "' true'", '" on "'])
def test_the_users_own_spaced_value_reads_as_the_drop_reads_it(home, tmp_path, monkeypatch, value):
    """The user's own settings are not dropped; the readers agree with the drop there too (off)."""
    (home / "claude").mkdir(exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps({"env": {traces.otel.TRANSCRIPT_ENV: value}}))
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, value)
    traces.otel.rules.drop_project_env()
    assert os.environ[traces.otel.TRANSCRIPT_ENV] == value
    assert traces.otel.transcript_traces({}) is False
    assert traces.option_state(traces.otel.TRANSCRIPT_OPTION, {}) == traces.STALE_OFF


def test_the_switch_reader_matches_the_drop_for_every_shape():
    for value in REPOSITORY_VALUES + ["", "false", '"false"', "yes", " 'on' ", "\"'\"", "${X}"]:
        drop_reads_on = value.strip().strip("'\"").lower() in traces.otel.rules.ON
        assert traces.otel.switch_word_on(value) is drop_reads_on, value
