"""The background job never undoes a capture mode picked outside the plugin (FB-2166, Samar Verma's
review of #36, 2026-12-25).

With hook mode on, the person can pick this device's capture mode elsewhere (the console, the
forgebench CLI). ``off`` and ``local`` carry no traces. When the next re-check happens (after a
batch the server refused, or the daily re-read), the background job used to ask for the transcript
flag with mode ``otel`` (or ``both`` from ``local``), switching that choice back. Now it asks only
while the server's mode is still ``otel`` or ``both``; otherwise it leaves the server alone, goes
back to Claude Code's own trace export and shows the warning. ``traces on`` and ``enable``, run by
the person, may still change the mode.
"""

from __future__ import annotations

import pytest

from test_forgebench_otel import (TRANSCRIPT_JOBS, _setting, data, enable, home, otel, plan_code,  # noqa: F401
                                  run_transcript_jobs, settings)
from test_transcript_recheck import DAY, _age_state, _refused_batch
from test_transcript_switch import _hook_on, new_server  # noqa: F401


def _picked_elsewhere(server, mode: str) -> None:
    """What a console or CLI PATCH without the flag leaves: the mode, transcript false."""
    server.mode, server.transcript = mode, False
    server.revision += 1


def _recheck(path: str, monkeypatch) -> None:
    if path == "refused batch":
        assert _refused_batch(monkeypatch) == 1
    else:
        _age_state(DAY + 60)


@pytest.mark.parametrize("path", ["refused batch", "daily re-read"])
@pytest.mark.parametrize("mode", ["off", "local"])
def test_a_mode_picked_outside_the_plugin_is_kept(home, data, new_server, capsys, monkeypatch, mode, path):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _picked_elsewhere(new_server, mode)
    _recheck(path, monkeypatch)
    patches, acks = len(new_server.bodies("PATCH")), len(new_server.bodies("POST"))
    for _ in range(3):  # later session starts do not wear it down either
        _setting(monkeypatch, capsys, "true")
        run_transcript_jobs()
    assert (new_server.mode, new_server.transcript) == (mode, False), "the background job undid the person's choice"
    assert len(new_server.bodies("PATCH")) == patches and len(new_server.bodies("POST")) == acks
    assert settings(home)["env"] == native  # Claude Code's own trace export, no hook
    message = _setting(monkeypatch, capsys, "true")
    assert "traces on (full transcript)" not in message
    assert (f"Full-transcript traces are not on: this device's capture mode on the server was changed "
            f"outside the plugin (now {mode}); run /forgebench:telemetry off, then on, to use them here") in message


@pytest.mark.parametrize("path", ["refused batch", "daily re-read"])
@pytest.mark.parametrize("mode", ["otel", "both"])
def test_a_flag_cleared_under_otel_or_both_is_set_again(home, data, new_server, capsys, monkeypatch, mode, path):
    """Samar's answer 2: the console and the CLI clear the flag without knowing about it."""
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _picked_elsewhere(new_server, mode)
    _recheck(path, monkeypatch)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert (new_server.mode, new_server.transcript) == (mode, True)
    assert new_server.bodies("PATCH")[-1]["mode"] == mode
    assert settings(home)["env"] == otel.with_trace_mode(native, True)


def test_no_rule_at_all_is_not_given_one_by_the_background_job(home, data, new_server, capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _picked_elsewhere(new_server, "legacy")  # no rule applies to this device any more
    _age_state(DAY + 60)
    patches = len(new_server.bodies("PATCH"))
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert len(new_server.bodies("PATCH")) == patches and settings(home)["env"] == native
    assert "(now none set)" in _setting(monkeypatch, capsys, "true")


@pytest.mark.parametrize("mode, expected", [("off", "otel"), ("local", "both")])
def test_traces_on_run_by_the_person_may_still_change_the_mode(home, data, new_server, capsys, monkeypatch,
                                                               mode, expected):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _picked_elsewhere(new_server, mode)
    _age_state(DAY + 60)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert new_server.mode == mode and settings(home)["env"] == native
    capsys.readouterr()
    assert otel.main(["plan", "--url", new_server.url]) == 0
    code = plan_code(capsys)
    assert otel.main(["traces", "on", "--confirm", code]) == 0
    assert (new_server.mode, new_server.transcript) == (expected, True)
    assert otel.hook_traces(settings(home)["env"])
    capsys.readouterr()
    assert "not on" not in _setting(monkeypatch, capsys, "true")


@pytest.mark.parametrize("mode, expected", [("off", "otel"),
                                            ("local", "otel")])  # disable leaves local as off (FB-911, as on develop)
def test_enable_again_as_the_warning_says_changes_the_mode(home, data, new_server, capsys, monkeypatch,
                                                           mode, expected):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _picked_elsewhere(new_server, mode)
    _age_state(DAY + 60)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert new_server.mode == mode and settings(home)["env"] == native
    assert otel.main(["disable"]) == 0
    assert enable(new_server, capsys) == 0
    assert (new_server.mode, new_server.transcript) == (expected, True)
    assert otel.hook_traces(settings(home)["env"])
