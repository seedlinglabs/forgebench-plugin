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
import time

import pytest

from test_forgebench_traces import (_saved_transcript_option, append_turn, home as home, no_sleep as no_sleep, payload,
                                    sent_prompts, server as server, simple_transcript, traces, write_settings)

CONTROL = "https://cp.test"


@pytest.fixture(autouse=True)
def _forget_drops():
    yield
    traces.otel.rules.LOST.clear()  # module state the drop of project variables leaves behind
    traces.otel.rules.UNUSED.clear()
    traces.otel.rules.EXPORTED.clear()
    traces.otel.rules.IGNORED_KEYS.clear()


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


@pytest.mark.parametrize("reverse", [False, True])
def test_foreign_installation_cannot_move_the_trace_destination(home, server, tmp_path, reverse):
    _split(home, server)
    settings = traces.read_settings()
    configs = [
        ("forgebench@forgebench", {"options": {"forgebench_url": CONTROL}}),
        ("forgebench@forgebench-dev", {"options": {"forgebench_url": "https://dev-control.test",
                                                 "data_plane_url": "https://foreign.test"}}),
    ]
    settings["pluginConfigs"] = dict(reversed(configs) if reverse else configs)
    (home / "claude" / "settings.json").write_text(json.dumps(settings))
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 1
    assert len(server.requests) == 1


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
    after = json.loads(traces.consent_path().read_text())
    recorded = after.pop(traces.EDITIONS, None)
    assert after == json.loads(before)  # no machine watermark moved, nothing deleted
    # an off saved in this edition's own entry is recorded for this edition only (review F2)
    assert (recorded is not None) is saved_off and (not recorded or set(recorded) == {traces.edition_tag()})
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


# Review F1: a switch value ``rules.drop_project_env`` does not read as on is kept (a repository may
# switch off), so the plugin's readers must never read it as on. Since Samar Verma's ruling
# (2026-12-24) the drop strips whitespace again after the quotes, and so does ``switch_word_on``.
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


# Samar Verma's ruling (FB-2191 owner, 2026-12-24): the drop strips whitespace again after the
# quotes, so a repository's quoted, spaced "on" no longer passes as an off and is dropped.
@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("value", ['"true "', "'true '", '" true"'])
@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_OPTION_SYNC", "CLAUDE_PLUGIN_OPTION_TELEMETRY",
                                  "CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES"])
def test_a_repositorys_quoted_spaced_on_is_dropped(home, tmp_path, monkeypatch, name, value, command):
    assert name in traces.otel.rules.SWITCH_ENV
    _project(tmp_path, monkeypatch, {name: value})
    monkeypatch.setenv(name, value)
    traces.otel.rules.drop_project_env(command=command)
    assert name not in os.environ


@pytest.mark.parametrize("value", ['"true "', "' true'", '" on "'])
def test_the_users_own_spaced_value_reads_as_the_drop_reads_it(home, tmp_path, monkeypatch, value):
    """The user's own settings are not dropped; the readers agree with the drop there too (on)."""
    (home / "claude").mkdir(exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps({"env": {traces.otel.TRANSCRIPT_ENV: value}}))
    monkeypatch.setenv(traces.otel.TRANSCRIPT_ENV, value)
    traces.otel.rules.drop_project_env()
    assert os.environ[traces.otel.TRANSCRIPT_ENV] == value
    assert traces.otel.transcript_traces({}) is True
    assert traces.option_state(traces.otel.TRANSCRIPT_OPTION, {}) == traces.ON


SWITCH_SHAPES = REPOSITORY_VALUES + ["", "false", '"false"', "yes", " 'on' ", "\"'\"", "${X}", '"tr ue"', '"no "',
                                     '"\ttrue\t"', "' 'true' '", '"true"x', "\u00a0true"]


@pytest.mark.parametrize("name", ["CLAUDE_PLUGIN_OPTION_SYNC", "CLAUDE_PLUGIN_OPTION_TELEMETRY",
                                  "CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES"])
@pytest.mark.parametrize("value", SWITCH_SHAPES)
def test_the_switch_reader_matches_the_drop_for_every_shape(tmp_path, monkeypatch, name, value):
    """What the drop itself keeps from a repository's settings, never what a copy of its rule says."""
    _project(tmp_path, monkeypatch, {name: value})
    monkeypatch.setenv(name, value)
    traces.otel.rules.drop_project_env()
    kept = os.environ.get(name)
    assert traces.otel.switch_word_on(value) is (kept is None), value  # read as on exactly when dropped


# Review F2: the gate stops at FOREIGN or at a hold (``owner_held``) before its saved-off check, so an
# off saved while the exporter was another edition's, or while whose it is couldn't be told, was
# never recorded: a turn typed then was sent once the exporter was this edition's and the option
# saved on again.
def _not_own(how):
    if how == "held":
        (traces.otel.state_dir() / "config.json").write_text("{not json")  # the CLI's profile unreadable
    elif how == "unlisted":
        (traces.otel.state_dir() / "config.json").write_text(json.dumps({"data_planes": {}}))
    else:  # this edition's URL is another deployment's
        os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = "https://other-edition.test"


@pytest.mark.parametrize("how", ["held", "unlisted", "url"])
def test_a_turn_typed_while_saved_off_and_not_own_is_never_sent(home, server, tmp_path, how):
    _split(home, server)
    profile = (traces.otel.state_dir() / "config.json").read_text()
    transcript = simple_transcript(tmp_path)
    assert traces.run(payload(transcript), sleep=no_sleep) == 1  # turn 1 sent
    sent = len(sent_prompts(server))
    _not_own(how)
    _saved_transcript_option(home, False)  # the user opts out
    assert traces.gate()[1] in (traces.FOREIGN, traces.UNKNOWN)
    time.sleep(0.05)
    append_turn(transcript, 2, time.time())  # typed while saved off
    traces.note_turn_start()
    assert traces.hook_main() == 0
    traces.run(payload(transcript), sleep=no_sleep)
    time.sleep(0.05)
    _saved_transcript_option(home, True)  # opts in again
    (traces.otel.state_dir() / "config.json").write_text(profile)
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = CONTROL
    append_turn(transcript, 3, time.time() + 0.5)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server)[sent:] == ["Prompt 3."]
    assert traces.EDITIONS not in json.loads(traces.consent_path().read_text())  # folded at the open check


def test_a_hold_with_the_options_on_still_sends_its_turns_afterwards(home, server, tmp_path):
    """Unchanged: a hold is temporary; with consent on, the turns typed during it are sent after."""
    _split(home, server)
    profile = (traces.otel.state_dir() / "config.json").read_text()
    transcript = simple_transcript(tmp_path)
    assert traces.run(payload(transcript), sleep=no_sleep) == 1
    sent = len(sent_prompts(server))
    _not_own("held")
    append_turn(transcript, 2, time.time())
    traces.note_turn_start()
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    assert traces.EDITIONS not in json.loads(traces.consent_path().read_text())
    (traces.otel.state_dir() / "config.json").write_text(profile)
    append_turn(transcript, 3, time.time() + 0.5)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server)[sent:] == ["Prompt 2.", "Prompt 3."]


def test_another_editions_off_never_moves_this_editions_watermark(home, server, tmp_path, monkeypatch):
    """The record is per edition: the exporter's owner keeps sending while the other edition is off."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    assert traces.run(payload(transcript), sleep=no_sleep) == 1
    with traces.consent_record() as data:
        traces._note_edition_off(data, "0" * 16, time.time() + 0.2, time.time() + 1)  # another edition
    before = json.loads(traces.consent_path().read_text())
    time.sleep(0.3)
    append_turn(transcript, 2, time.time() - 0.2)  # started while the other edition was off
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server)[-1] == "Prompt 2."
    after = json.loads(traces.consent_path().read_text())
    assert after[traces.EDITIONS] == before[traces.EDITIONS] and not after.get("closed")


def test_a_busy_lock_records_the_editions_off_beside_it(home, server, tmp_path, monkeypatch):
    _split(home, server)
    traces.private_dir(traces.traces_dir())
    _not_own("url")
    _saved_transcript_option(home, False)
    with traces.file_lock(traces.traces_dir() / "locks" / "consent.lock", 5):
        assert traces.cheap_state() == traces.FOREIGN
    marks = [p.name for p in traces.marks_dir().iterdir()]
    assert len(marks) == 1 and traces.MARK_NAME.match(marks[0])[2] == "e"
    assert f"-e-{traces.edition_tag()}-" in marks[0]
    with traces.consent_record() as data:
        assert set(data[traces.EDITIONS]) == {traces.edition_tag()}
    assert not list(traces.marks_dir().iterdir())


def test_an_edition_mark_never_closes_the_machine_record(home):
    traces.private_dir(traces.traces_dir())
    traces.write_mark(time.time() - 5, "a" * 16, edition=True)
    traces.write_mark(time.time() - 5, None, edition=True)  # no tag: nothing written
    with traces.consent_record() as data:
        assert data == {traces.EDITIONS: {"a" * 16: pytest.approx(time.time() - 5, abs=1)}}


def test_a_hold_that_starts_after_the_last_check_stops_the_drain(home, server, tmp_path, monkeypatch):
    """Review F3: the drain re-reads the gate under the outbox lock, after ``still_on``: a hold
    (here the administrator's pin of another plane) that started while the worker ran sends
    nothing and keeps the batch; it is sent once the hold ends."""
    _split(home, server)
    real, calls = traces.still_on, []

    def hold_after_the_drain_check():
        result = real()
        calls.append(result)
        if len(calls) == 2:  # the check before the drain (the first is before the collect)
            _pin(home, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL="https://pinned.corp.test")
        return result

    monkeypatch.setattr(traces, "still_on", hold_after_the_drain_check)
    transcript = simple_transcript(tmp_path)
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    assert server.requests == [] and len(calls) == 2
    stored = [p for p in traces.traces_dir().rglob("*") if p.is_file() and p.parent.parent.parent.name == "outbox"]
    assert stored  # kept for later
    monkeypatch.setattr(traces, "still_on", real)
    (home / "managed" / "managed-settings.json").unlink()
    assert traces.run(payload(transcript), sleep=no_sleep) == 1
    assert len(server.requests) == 1


def test_a_changed_key_after_the_last_check_stops_the_drain(home, server, tmp_path, monkeypatch):
    """The same recheck: the batch was stashed for the key the worker started with; a gate whose
    key or endpoint changed since sends nothing now (the next firing switches account)."""
    write_settings(home, server.url)
    real, calls = traces.gate, []

    def key_changes_before_the_drain(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(result)
        if len(calls) == 2 and result[0]:
            return (result[0][0], "sk_other", result[0][2]), result[1]
        return result

    monkeypatch.setattr(traces, "gate", key_changes_before_the_drain)
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 0
    assert server.requests == [] and len(calls) == 2


def test_the_administrators_pinned_control_plane_makes_the_exporter_this_editions(home, server, tmp_path, monkeypatch):
    """``own_exporter`` reads this edition's URL through ``launcher.with_pinned_control``: with only
    the default URL set, the administrator's pinned control plane is this edition's, so its data
    plane's exporter is sent to (not foreign)."""
    _split(home, server)
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", raising=False)  # only the default
    monkeypatch.setattr(traces.otel, "configured_url", lambda: None)
    _pin(home, FORGEBENCH_URL=CONTROL, FORGEBENCH_DATA_PLANE_URL=server.url)
    settings = traces.read_settings()
    assert traces.own_exporter(traces.otel.env_of(settings), settings)
    target, scope = traces.gate()
    assert scope == traces.OPEN and target[0].startswith(server.url)
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 1


def test_an_unconfirmed_data_plane_variable_holds_through_rules_refusal(home, server, tmp_path, monkeypatch):
    """``hold_reason`` asks FB-2191's ``rules.refusal`` first: a ``FORGEBENCH_DATA_PLANE_URL``
    nothing on this machine confirms (a project can set it) holds; nothing is sent or moved."""
    _split(home, server)
    monkeypatch.setenv("FORGEBENCH_DATA_PLANE_URL", "https://unconfirmed.corp.test")
    settings = traces.read_settings()
    control = traces.otel.export_control(settings)
    assert traces.otel.rules.refusal(control, None, traces.otel.managed_paths())
    assert traces.hold_reason(settings)
    before = traces.consent_path().read_text()
    assert traces.gate() == (None, traces.UNKNOWN)
    assert traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep) == 0
    assert server.requests == [] and traces.consent_path().read_text() == before
    # each of FB-2191's helpers counts on its own (they overlap today; none is left to the others)
    monkeypatch.setattr(traces.otel, "exporter_moved", lambda _settings: None)
    assert traces.hold_reason(settings)
    monkeypatch.setattr(traces.otel.rules, "refusal", lambda *_: None)
    assert traces.hold_reason(settings)  # rules.hold_reason, as the headers helper applies it
    monkeypatch.setattr(traces.otel.rules, "hold_reason", lambda *_: None)
    assert traces.hold_reason(settings) is None


def test_a_prompt_alone_records_the_editions_off_while_the_exporter_is_foreign(home, server):
    """The UserPromptSubmit check goes through ``gate``: it records the off too (not only Stop)."""
    _split(home, server)
    traces.private_dir(traces.traces_dir())
    _not_own("url")
    _saved_transcript_option(home, False)
    traces.note_turn_start()
    assert set(json.loads(traces.consent_path().read_text())[traces.EDITIONS]) == {traces.edition_tag()}


# FB-2237 (Samar Verma): the plugin's requests to this machine go through no proxy, whatever
# HTTP_PROXY names; a repository can name one, and on http it would read the key. The trace hook
# sends the same key, and the turn, so it follows the same rule.
@pytest.fixture
def proxied(monkeypatch):
    from test_forgebench_traces import FakeServer

    proxy = FakeServer()
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy.url)
        monkeypatch.setenv(name.lower(), proxy.url)
    yield proxy
    proxy.httpd.shutdown()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_turn_for_a_loopback_address_goes_through_no_proxy(home, server, proxied, host):
    result = traces.post(server.endpoint.replace("127.0.0.1", host), "sk_good", "dev-1", b"{}")
    assert result.outcome == "sent"
    assert len(server.requests) == 1 and proxied.requests == []


def test_a_turn_for_another_address_keeps_the_users_proxy():
    assert not any(isinstance(h, traces.urllib.request.ProxyHandler) and not h.proxies
                   for h in traces._opener("https://otlp.example.test/v1/traces").handlers)


def test_a_transcript_flag_refusal_never_repeats_a_password(home, monkeypatch):
    settings = {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://u:pw@cp.example.test/v1/telemetry/otlp"}}
    monkeypatch.setattr(traces.otel, "export_control", lambda _s: "https://u:pw@cp.example.test")
    monkeypatch.setattr(traces.otel, "current_key", lambda _s: "sk_good")
    with pytest.raises(traces.otel.Refused) as refused:
        traces.otel.sync_transcript(settings, True)
    assert "pw" not in str(refused.value) and "u:" not in str(refused.value)
