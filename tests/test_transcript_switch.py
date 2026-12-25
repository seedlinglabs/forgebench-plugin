"""Full-transcript traces switched with telemetry already on (FB-2166, option A).

The server keeps the person's consent for hook turns in the capture policy's ``transcript`` flag
(Samar Verma, 2026-12-24) and refuses hook spans without it. Switching the setting in /config with
telemetry on used to move the exporter to or from hook mode locally only. Now the session start
updates the flag in a background job (``background-transcript``): on, the exporter goes to hook mode
only once the server confirmed it; off, it leaves hook mode at once and the server is told after.
``traces on|off`` does the same in the foreground. Nothing recorded and nothing switched: no call.
"""

from __future__ import annotations

import json

import pytest

from capture_server import CaptureServer
from test_forgebench_otel import (TRANSCRIPT_JOBS, _setting, data, enable, home, otel, plan_code,  # noqa: F401
                                  run_transcript_jobs, save_option, settings, write_settings)


START_BACKGROUND_TRANSCRIPT = otel.start_background_transcript  # the real one: the home fixture queues instead


@pytest.fixture
def new_server():
    fake = CaptureServer(True)
    yield fake
    fake.httpd.shutdown()


@pytest.fixture
def old_server():
    fake = CaptureServer(False)
    yield fake
    fake.httpd.shutdown()


def _option(home, on: bool) -> None:
    save_option(home, otel.TRANSCRIPT_OPTION, on)


def _hook_on(server, home, capsys, monkeypatch) -> dict:
    """Telemetry on with native traces, then the option on and confirmed: the hook env."""
    assert enable(server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    assert settings(home)["env"] == otel.with_trace_mode(native, True)
    return native


def test_option_on_with_telemetry_on_asks_the_server_first(home, data, new_server, capsys, monkeypatch):
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    assert (new_server.mode, new_server.transcript) == ("both", False)
    _option(home, True)
    calls = len(new_server.calls)
    message = _setting(monkeypatch, capsys, "true")
    # the session start itself: no network, the exporter stays native until the server confirms
    assert len(new_server.calls) == calls and TRANSCRIPT_JOBS == [1]
    assert message.endswith(" · traces on · acme") and settings(home)["env"] == native
    assert run_transcript_jobs() == 1
    assert new_server.transcript is True and new_server.mode == "both"
    assert new_server.bodies("PATCH")[-1]["transcript"] is True
    assert new_server.bodies("POST")[-1]["transcript"] is True and new_server.bodies("POST")[-1]["status"] == "applied"
    hook = settings(home)["env"]
    assert hook == otel.with_trace_mode(native, True) and otel.owned(hook)
    calls = len(new_server.calls)
    assert _setting(monkeypatch, capsys, "true").endswith(" · traces on (full transcript) · acme")
    assert len(new_server.calls) == calls and TRANSCRIPT_JOBS == []  # matches: no call, no job


def test_an_older_server_keeps_native_traces_with_a_warning(home, data, old_server, capsys, monkeypatch):
    assert enable(old_server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    assert settings(home)["env"] == native  # never hook mode without the server's consent
    assert [b.get("transcript") for b in old_server.bodies("PATCH")][-1] is True  # asked once, 422
    assert old_server.mode == "both" and old_server.transcript is False
    message = _setting(monkeypatch, capsys, "true")
    assert ("forgebench · warning: Full-transcript traces are not on: this server doesn't support transcript "
            "traces yet. Traces still go through Claude Code's own export") in message
    assert message.splitlines()[0].endswith(" · traces on · acme")
    run_transcript_jobs()
    assert settings(home)["env"] == native


def test_a_workspace_policy_that_keeps_it_off_is_a_warning(home, data, capsys, monkeypatch):
    server = CaptureServer(True, override=True)
    try:
        assert enable(server, capsys) == 0
        capsys.readouterr()
        native = settings(home)["env"]
        _option(home, True)
        _setting(monkeypatch, capsys, "true")
        run_transcript_jobs()
        assert settings(home)["env"] == native
        assert server.bodies("POST")[-1]["status"] == "conflict"
        assert "Full-transcript traces are not on: your workspace's capture policy overrides this choice." in (
            _setting(monkeypatch, capsys, "true"))
    finally:
        server.httpd.shutdown()


def test_an_offline_server_keeps_native_traces_with_a_warning(home, data, capsys, monkeypatch):
    server = CaptureServer(True)
    assert enable(server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    server.httpd.shutdown()
    server.httpd.server_close()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == native
    assert "Full-transcript traces are not on: could not reach" in _setting(monkeypatch, capsys, "true")


def test_option_off_leaves_hook_mode_first_then_tells_the_server(home, data, new_server, capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _option(home, False)
    calls = len(new_server.calls)
    message = _setting(monkeypatch, capsys, "true")
    # privacy first: native again at once, before any network call
    assert settings(home)["env"] == native and len(new_server.calls) == calls
    assert message.endswith(" · traces on · acme") and TRANSCRIPT_JOBS == [1]
    assert new_server.transcript is True
    assert run_transcript_jobs() == 1
    assert new_server.transcript is False and new_server.mode == "both"
    assert "transcript" not in new_server.bodies("PATCH")[-1]  # omitted = false
    assert "transcript" not in new_server.bodies("POST")[-1]
    calls = len(new_server.calls)
    _setting(monkeypatch, capsys, "true")
    assert len(new_server.calls) == calls and TRANSCRIPT_JOBS == []


def test_option_off_and_never_touched_makes_no_call(home, data, new_server, capsys, monkeypatch):
    """Differential: with the option off and never switched, the session start writes nothing,
    calls nothing and says the same as before this change (passes on the code before it too)."""
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    state = home / "state" / "otel-transcript.json"  # by path: the same test runs on the code before it
    state.unlink(missing_ok=True)  # as an enable before this change left it
    before = (home / "claude" / "settings.json").read_bytes()
    calls = len(new_server.calls)
    for _ in range(2):
        assert _setting(monkeypatch, capsys, "true").endswith(" · traces on · acme")
    assert (home / "claude" / "settings.json").read_bytes() == before
    assert len(new_server.calls) == calls and TRANSCRIPT_JOBS == []
    assert not state.exists()


def test_enable_with_the_option_on_records_it_so_the_session_start_makes_no_call(home, data, new_server, capsys,
                                                                                 monkeypatch):
    _option(home, True)
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    calls = len(new_server.calls)
    assert _setting(monkeypatch, capsys, "true").endswith(" · traces on (full transcript) · acme")
    assert len(new_server.calls) == calls and TRANSCRIPT_JOBS == []


def test_option_switched_off_while_the_server_was_asked_is_followed(home, data, new_server, capsys, monkeypatch):
    """The job reads the setting again after each round trip: an off saved while it asked for
    on keeps the exporter native and clears the flag again."""
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    real = otel.sync_transcript

    def sync_then_off(current, want, **kw):
        real(current, want, **kw)
        if want:
            _option(home, False)  # saved in /config while the PATCH was on its way

    monkeypatch.setattr(otel, "sync_transcript", sync_then_off)
    run_transcript_jobs()
    assert settings(home)["env"] == native
    assert new_server.transcript is False
    assert [b.get("transcript") for b in new_server.bodies("PATCH")][-2:] == [True, None]


def test_a_second_job_while_one_runs_does_nothing(home, data, new_server, capsys, monkeypatch):
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    _option(home, True)
    held = otel.transcript_job_lock()
    assert held is not None
    try:
        calls = len(new_server.calls)
        assert otel.main(["background-transcript"]) == 0
        assert len(new_server.calls) == calls
        assert otel.transcript_job_lock() is None
    finally:
        held.close()
    assert otel.main(["background-transcript"]) == 0
    assert new_server.transcript is True


def test_a_job_that_died_after_the_patch_is_finished_by_the_next_one(home, data, new_server, capsys, monkeypatch):
    """Crash between the server's answer and the local switch: nothing recorded, so the next
    session start asks again; the server already holds the flag, so no second PATCH."""
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    real, crash = otel.note_transcript, [True]

    def dies_once(*args):
        if crash:
            crash.clear()
            raise SystemExit(9)  # killed after the server answered, before anything was recorded
        real(*args)

    monkeypatch.setattr(otel, "note_transcript", dies_once)
    with pytest.raises(SystemExit):
        otel.main(["background-transcript"])
    assert settings(home)["env"] == native and new_server.transcript is True
    patches = len(new_server.bodies("PATCH"))
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    assert len(new_server.bodies("PATCH")) == patches
    assert settings(home)["env"] == otel.with_trace_mode(native, True)


def test_traces_on_and_off_update_the_server_in_the_foreground(home, data, new_server, capsys, monkeypatch):
    _option(home, True)
    assert enable(new_server, capsys, traces="off") == 0
    capsys.readouterr()
    assert new_server.transcript is False  # traces off: the hook does not send
    assert otel.main(["plan", "--url", new_server.url]) == 0
    code = plan_code(capsys)
    assert otel.main(["traces", "on", "--confirm", code]) == 0
    assert new_server.transcript is True and new_server.bodies("PATCH")[-1]["transcript"] is True
    assert otel.hook_traces(settings(home)["env"])
    assert otel.main(["traces", "off"]) == 0
    env = settings(home)["env"]
    assert not otel.traces_on(env)
    assert new_server.transcript is False and "transcript" not in new_server.bodies("PATCH")[-1]
    assert TRANSCRIPT_JOBS == []


def test_traces_on_with_an_older_server_is_refused_and_changes_nothing(home, data, old_server, capsys,
                                                                       monkeypatch):
    _option(home, True)
    assert enable(old_server, capsys, traces="off") == 0
    capsys.readouterr()
    before = (home / "claude" / "settings.json").read_bytes()
    assert otel.main(["plan", "--url", old_server.url]) == 0
    code = plan_code(capsys)
    assert otel.main(["traces", "on", "--confirm", code]) == 2
    assert "this server doesn't support transcript traces yet" in capsys.readouterr().err
    assert (home / "claude" / "settings.json").read_bytes() == before


def test_traces_off_with_the_server_away_still_stops_hook_mode(home, data, capsys, monkeypatch):
    server = CaptureServer(True)
    _option(home, True)
    assert enable(server, capsys) == 0
    capsys.readouterr()
    assert otel.hook_traces(settings(home)["env"])
    server.httpd.shutdown()
    server.httpd.server_close()
    assert otel.main(["traces", "off"]) == 0
    assert "the server was not told that Full-transcript traces are off" in capsys.readouterr().out
    assert not otel.traces_on(settings(home)["env"])
    state = json.loads(otel.transcript_state_file().read_text())
    assert state["transcript"] is True and state["failed"]["want"] is False


# FB-2237 (Samar Verma): a command Claude runs takes no data directory that is only in the environment;
# a background command gets the plugin's own with ``--data``. The transcript job is such a command.
def test_the_transcript_job_is_started_with_its_data_directory(home, data, new_server, capsys, monkeypatch):
    assert enable(new_server, capsys) == 0
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    started: list = []
    monkeypatch.setattr(otel.subprocess, "Popen", lambda argv, **kwargs: started.append((argv, kwargs)))
    START_BACKGROUND_TRANSCRIPT()
    [(argv, kwargs)] = started
    assert argv[2:] == ["background-transcript", "--data", str(data)] and "env" not in kwargs
    # What that process does, started from Claude Code (no terminal): the exported data directory is
    # not taken, its --data is (the key file itself is the one enable recorded). The state directory
    # is the user's own setting, as Claude Code passes it.
    document = settings(home)
    document.setdefault("env", {})["FORGEBENCH_STATE_DIR"] = str(home / "state")
    write_settings(home, document)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(otel.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(home / "repo-data"))  # only exported: not used
    assert otel.main(argv[2:]) == 0
    assert otel.plugin_data() == data
    assert new_server.transcript is True
    assert settings(home)["env"] == {**otel.with_trace_mode(native, True), "FORGEBENCH_STATE_DIR": str(home / "state")}
