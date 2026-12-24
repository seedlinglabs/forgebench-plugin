"""What the server confirmed about Full-transcript traces is not trusted forever (FB-2166 verify, 2026-12-24).

The server's ``transcript`` flag can be cleared outside the plugin: a ``forgebench setup --capture``
PATCH without it, the web console, an administrator's rule, a workspace switched through another key.
The plugin then must not stay in hook mode (Claude Code's own trace export off) while the server
refuses every hook turn. So: a whole batch the server refuses for want of consent drops the record
and puts Claude Code's own trace export back; a confirmed "on" is read again after a day; the record
is per key too; a refused "on" in hook mode leaves hook mode. Also: enable against a server without
a capture policy is refused with the option on; a failure noted before a later success shows no
warning; ``traces on`` waits for the background job; a refusal for good is not retried every session.
"""

from __future__ import annotations

import json
import time
import urllib.error

import pytest

from capture_server import CaptureServer
from test_forgebench_otel import (TRANSCRIPT_JOBS, _setting, data, enable, home, otel, plan_code,  # noqa: F401
                                  run_transcript_jobs, settings, write_settings)
from test_forgebench_traces import FakeServer
from test_transcript_switch import _hook_on, _option, new_server, old_server  # noqa: F401

import forgebench_traces as traces

DAY = 24 * 3600
NO_CONSENT = "full-transcript capture is not enabled"  # the control plane's reason (traces.NO_CONSENT)


def _age_state(seconds: float, part: str | None = None) -> None:
    """Move the record's time (or its failure's) back by ``seconds``."""
    path = otel.transcript_state_file()
    state = json.loads(path.read_text())
    target = state[part] if part else state
    target["at"] -= seconds
    path.write_text(json.dumps(state))


def _refused_batch(monkeypatch, message=NO_CONSENT) -> int:
    """One stashed batch of the hook, answered as the control plane answers a hook export without
    transcript consent (every span in partialSuccess). Returns what drain returned."""
    endpoint = "http://127.0.0.1:9/v1/telemetry/otlp/v1/traces"  # never reached: the answer is given below
    key, device = otel.current_key(otel.read_json(otel.settings_path())), otel.device_id()
    body = traces.encode_body([{"traceId": "a" * 32, "spanId": "b" * 16, "name": "turn"}],
                              traces.resource_attributes(device, "s"))
    traces.stash(traces.outbox_dir(endpoint, key), body)
    answer = traces.Result("sent", "1 span(s) rejected", 200,
                           no_consent=message == NO_CONSENT)
    monkeypatch.setattr(traces, "send_with_retry", lambda *a, **k: answer)
    return traces.drain(endpoint, key, device, sleep=lambda _: None)


# --------------------------------------------------------------------------- F1 (a): the hook is refused


def test_a_hook_batch_refused_for_consent_goes_back_to_native_and_asks_again(home, data, new_server, capsys,
                                                                             monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    new_server.transcript = False  # e.g. `forgebench setup --capture otel` PATCHed without the key
    new_server.revision += 1
    assert _refused_batch(monkeypatch) == 1
    assert settings(home)["env"] == native  # Claude Code's own trace export: no transcript content
    # The "on" is made stale, not dropped (verify 3, F1): not confirmed, so no hook mode on it,
    # but still recorded, so a later opt-out tells the server.
    state = json.loads(otel.transcript_state_file().read_text())
    assert state["transcript"] is True and state["at"] == 0
    assert not otel.transcript_confirmed(otel.read_json(otel.settings_path()), True)
    message = _setting(monkeypatch, capsys, "true")
    assert message.endswith(" · traces on · acme") and TRANSCRIPT_JOBS == [1]
    assert run_transcript_jobs() == 1  # the plugin's opt-in is the consent: asked for again
    assert new_server.transcript is True and new_server.bodies("PATCH")[-1]["transcript"] is True
    assert settings(home)["env"] == otel.with_trace_mode(native, True)


def test_a_hook_batch_refused_by_a_workspace_rule_stays_native_with_a_warning(home, data, new_server, capsys,
                                                                              monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    new_server.transcript, new_server.override = False, True  # an administrator's rule
    _refused_batch(monkeypatch)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == native
    message = _setting(monkeypatch, capsys, "true")
    assert message.splitlines()[0].endswith(" · traces on · acme")
    assert "Full-transcript traces are not on: your workspace's capture policy overrides this choice" in message


def test_other_rejections_keep_hook_mode(home, data, new_server, capsys, monkeypatch):
    hook = otel.with_trace_mode(_hook_on(new_server, home, capsys, monkeypatch), True)
    _refused_batch(monkeypatch, "span id conflict")
    assert settings(home)["env"] == hook
    assert json.loads(otel.transcript_state_file().read_text())["transcript"] is True


@pytest.fixture
def otlp():
    fake = FakeServer()
    yield fake
    fake.httpd.shutdown()


def _body(spans: int) -> bytes:
    return traces.encode_body([{"traceId": "a" * 32, "spanId": f"{n:016x}", "name": "turn"} for n in range(spans)],
                              traces.resource_attributes("dev-1", "s"))


REASON = ("span capture is off for this person or device, or full-transcript capture is not enabled for them "
          "(it needs capture mode 'otel' or 'both' with 'transcript' set)")  # the control plane's text


@pytest.mark.parametrize("rejected, message, refused", [
    (2, REASON, True),
    (1, REASON, False),  # only some: a turn from before the consent, not the consent itself
    (2, "span id conflict", False),
    (2, None, False),
])
def test_post_tells_a_whole_batch_refused_for_consent(otlp, rejected, message, refused):
    partial = {"rejectedSpans": rejected, **({"errorMessage": message} if message else {})}
    otlp.script = [(200, {"partialSuccess": partial})]
    result = traces.post(otlp.endpoint, "k", "d", _body(2))
    assert result.outcome == "sent" and result.no_consent is refused
    assert REASON not in result.detail  # no server text in the log


# --------------------------------------------------------------------------- F1 (b): read again after a day


def test_a_day_old_confirmation_is_read_again(home, data, new_server, capsys, monkeypatch):
    """The reviewer's repro (stale record): the flag cleared on the server, sessions keep starting."""
    native = _hook_on(new_server, home, capsys, monkeypatch)
    new_server.transcript, new_server.override = False, True
    new_server.revision += 1
    calls = len(new_server.calls)
    _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [] and len(new_server.calls) == calls  # fresh: no call, as before
    _age_state(DAY + 60)
    for _ in range(3):
        msg = _setting(monkeypatch, capsys, "true")
        run_transcript_jobs()
    assert len(new_server.calls) > calls
    assert settings(home)["env"] == native, "hook mode kept although the server no longer holds consent"
    assert "traces on (full transcript)" not in msg


def test_a_day_old_confirmation_still_held_is_renewed_without_a_patch(home, data, new_server, capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _age_state(DAY + 60)
    patches = len(new_server.bodies("PATCH"))
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    assert len(new_server.bodies("PATCH")) == patches
    assert settings(home)["env"] == otel.with_trace_mode(native, True)
    calls = len(new_server.calls)
    _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [] and len(new_server.calls) == calls


def test_a_day_old_confirmation_with_the_server_away_keeps_hook_mode_quietly(home, data, new_server, capsys,
                                                                            monkeypatch):
    hook = otel.with_trace_mode(_hook_on(new_server, home, capsys, monkeypatch), True)
    _age_state(DAY + 60)
    new_server.httpd.shutdown()
    new_server.httpd.server_close()
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    assert settings(home)["env"] == hook  # no answer is not a refusal; the hook's own refusal is the check
    assert "not on" not in _setting(monkeypatch, capsys, "true")


def test_another_key_is_another_record(home, data, new_server, capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    otel.helper_key_file().write_text("sk_other")  # e.g. the CLI's key for another workspace copied in
    calls = len(new_server.calls)
    _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [1]
    run_transcript_jobs()
    assert len(new_server.calls) > calls
    assert settings(home)["env"] == native  # refused for that key (401): not hook mode on its behalf
    assert "Full-transcript traces are not on" in _setting(monkeypatch, capsys, "true")


def test_the_record_holds_no_key(home, data, new_server, capsys, monkeypatch):
    _hook_on(new_server, home, capsys, monkeypatch)
    assert "sk_good" not in otel.transcript_state_file().read_text()


# --------------------------------------------------------------------------- F1 (c): refused in hook mode


def test_a_refused_on_in_hook_mode_leaves_hook_mode(home, data, new_server, capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    otel.transcript_state_file().unlink()  # nothing recorded (an older plugin's state), hook mode on
    new_server.transcript, new_server.override = False, True
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == native
    message = _setting(monkeypatch, capsys, "true")
    assert "Traces still go through Claude Code's own export" in message
    assert "traces on (full transcript)" not in message


# --------------------------------------------------------------------------- F2: enable without capture policy


def _no_capture_policy(monkeypatch):
    real = otel.http

    def http(url, *a, **k):
        if "/capture-policy" in url:
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)
        return real(url, *a, **k)

    monkeypatch.setattr(otel, "http", http)


def test_enable_with_the_option_on_and_no_capture_policy_is_refused(home, data, new_server, capsys, monkeypatch):
    _no_capture_policy(monkeypatch)
    _option(home, True)
    before = (home / "claude" / "settings.json").read_bytes()
    assert enable(new_server, capsys) == 2
    assert "this server doesn't support transcript traces yet" in capsys.readouterr().err
    assert (home / "claude" / "settings.json").read_bytes() == before
    assert not otel.transcript_state_file().exists()


def test_enable_with_the_option_off_and_no_capture_policy_works_as_before(home, data, new_server, capsys,
                                                                          monkeypatch):
    _no_capture_policy(monkeypatch)
    assert enable(new_server, capsys) == 0
    assert otel.traces_on(settings(home)["env"]) and not otel.hook_traces(settings(home)["env"])


# --------------------------------------------------------------------------- F3: the warning and the lock


def test_a_failure_noted_before_a_later_success_shows_no_warning(home, data, new_server, capsys, monkeypatch):
    """The reviewer's repro: the loser of a race notes its 409 after the winner's record."""
    _hook_on(new_server, home, capsys, monkeypatch)
    otel.note_transcript_failed(True, "the capture policy was not changed (HTTP 409)")
    message = _setting(monkeypatch, capsys, "true")
    assert "not on" not in message and message.endswith(" · traces on (full transcript) · acme")


def test_traces_on_waits_for_the_background_job(home, data, new_server, capsys, monkeypatch):
    _option(home, True)
    assert enable(new_server, capsys, traces="off") == 0
    capsys.readouterr()
    before = (home / "claude" / "settings.json").read_bytes()
    assert otel.main(["plan", "--url", new_server.url]) == 0
    code = plan_code(capsys)
    monkeypatch.setattr(otel, "TRANSCRIPT_LOCK_WAIT", 0.3, raising=False)
    held = otel.transcript_job_lock()  # a background job asking the server right now
    try:
        patches = len(new_server.bodies("PATCH"))
        assert otel.main(["traces", "on", "--confirm", code]) == 2
        assert "still running" in capsys.readouterr().err
        assert len(new_server.bodies("PATCH")) == patches
        assert (home / "claude" / "settings.json").read_bytes() == before
    finally:
        held.close()
    assert otel.main(["traces", "on", "--confirm", code]) == 0
    assert new_server.transcript is True and otel.hook_traces(settings(home)["env"])


# --------------------------------------------------------------------------- F4: back off after a refusal


def test_a_refusal_for_good_is_not_asked_again_every_session(home, data, old_server, capsys, monkeypatch):
    assert enable(old_server, capsys) == 0
    capsys.readouterr()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1
    patches = len(old_server.bodies("PATCH"))
    message = _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == []  # 422 a moment ago: not again
    assert "it is tried again in a day, or at the next session start once the setting" in message
    _age_state(DAY + 60, "failed")
    _setting(monkeypatch, capsys, "true")
    assert run_transcript_jobs() == 1 and len(old_server.bodies("PATCH")) == patches + 1


def test_a_changed_setting_ends_the_backoff(home, data, old_server, capsys, monkeypatch):
    assert enable(old_server, capsys) == 0
    capsys.readouterr()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    _option(home, False)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [1]


def test_a_changed_key_ends_the_backoff(home, data, old_server, capsys, monkeypatch):
    assert enable(old_server, capsys) == 0
    capsys.readouterr()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    otel.helper_key_file().write_text("sk_other")
    _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [1]


def test_a_network_failure_is_tried_again_at_the_next_session_start(home, data, capsys, monkeypatch):
    server = CaptureServer(True)
    assert enable(server, capsys) == 0
    capsys.readouterr()
    server.httpd.shutdown()
    server.httpd.server_close()
    _option(home, True)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    message = _setting(monkeypatch, capsys, "true")
    assert TRANSCRIPT_JOBS == [1] and "it is tried again at the next session start" in message


def test_the_hook_reads_the_control_planes_reason():
    assert traces.NO_CONSENT == NO_CONSENT and NO_CONSENT in REASON


# --------------------------------------------------------------------------- verify 3, F1: an opt-out after a forget


def _opt_out_reaches_the_server(home, new_server, capsys, monkeypatch) -> None:
    """Full-transcript traces switched off (telemetry still on): the next session starts tell the
    server, which then holds no transcript consent."""
    _option(home, False)
    for _ in range(2):
        _setting(monkeypatch, capsys, "true")
        run_transcript_jobs()
    assert new_server.transcript is False, "the server still holds transcript consent after the opt-out"
    assert "transcript" not in new_server.bodies("PATCH")[-1]  # omitted = false


def test_an_opt_out_after_a_refused_batch_clears_the_server(home, data, new_server, capsys, monkeypatch):
    """The whole-batch rule can fire while the server still holds the flag (a stashed turn older
    than an erasure cutoff gets the same reason): the opt-out must still reach the server."""
    native = _hook_on(new_server, home, capsys, monkeypatch)
    otlp_server = FakeServer()
    try:
        key, device = otel.current_key(otel.read_json(otel.settings_path())), otel.device_id()
        body = traces.encode_body([{"traceId": "c" * 32, "spanId": "d" * 16, "name": "turn"}],
                                  traces.resource_attributes(device, "s"))
        traces.stash(traces.outbox_dir(otlp_server.endpoint, key), body)
        otlp_server.script = [(200, {"partialSuccess": {
            "rejectedSpans": 1, "errorMessage": f"1 span(s) were not stored: {REASON}"}})]
        traces.drain(otlp_server.endpoint, key, device, sleep=lambda _: None)  # the real post()
    finally:
        otlp_server.httpd.shutdown()
    assert settings(home)["env"] == native and new_server.transcript is True
    _opt_out_reaches_the_server(home, new_server, capsys, monkeypatch)


def _recheck_answers(monkeypatch, code: int) -> None:
    """The daily re-check's GET of the capture policy is answered ``code`` once."""
    real, hits = otel.http, []

    def http(url, *a, **k):
        if "/capture-policy" in url and not hits:
            hits.append(url)
            raise urllib.error.HTTPError(url, code, "x", {}, None)
        return real(url, *a, **k)

    monkeypatch.setattr(otel, "http", http)


@pytest.mark.parametrize("code", [408, 425, 429])
def test_a_try_again_later_on_the_recheck_keeps_hook_mode_quietly(home, data, new_server, capsys, monkeypatch,
                                                                 code):
    hook = otel.with_trace_mode(_hook_on(new_server, home, capsys, monkeypatch), True)
    _age_state(DAY + 60)
    _recheck_answers(monkeypatch, code)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == hook  # as with no answer: not a refusal
    assert "not on" not in _setting(monkeypatch, capsys, "true")
    _opt_out_reaches_the_server(home, new_server, capsys, monkeypatch)


def test_a_refused_recheck_goes_native_warns_and_an_opt_out_still_clears_the_server(home, data, new_server,
                                                                                    capsys, monkeypatch):
    native = _hook_on(new_server, home, capsys, monkeypatch)
    _age_state(DAY + 60)
    _recheck_answers(monkeypatch, 403)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == native
    state = json.loads(otel.transcript_state_file().read_text())
    assert state["transcript"] is True and state["at"] == 0  # stale, still recorded
    message = _setting(monkeypatch, capsys, "true")  # this start asks again (and gets it)
    assert "Full-transcript traces are not on" in message  # the stale "on" does not hide the warning
    _opt_out_reaches_the_server(home, new_server, capsys, monkeypatch)


def test_a_transient_answer_does_not_keep_hook_mode_on_a_stale_on(home, data, new_server, capsys, monkeypatch):
    """The hook made the record stale but could not leave hook mode: a server away at the next
    start does not count as confirming it."""
    native = _hook_on(new_server, home, capsys, monkeypatch)
    otel.forget_transcript()  # hook mode still set
    new_server.httpd.shutdown()
    new_server.httpd.server_close()
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert settings(home)["env"] == native


def test_the_job_does_not_go_to_hook_mode_on_a_record_made_stale_meanwhile(home, data, new_server, capsys,
                                                                          monkeypatch):
    """The trace hook does not take the job's lock: a forget right after the job's confirmation
    wins, and the job leaves the exporter as it is."""
    enable(new_server, capsys)
    capsys.readouterr()
    native = settings(home)["env"]
    _option(home, True)
    real = otel.note_transcript

    def note_then_forget(*a, **k):
        real(*a, **k)
        otel.forget_transcript()

    monkeypatch.setattr(otel, "note_transcript", note_then_forget)
    _setting(monkeypatch, capsys, "true")
    run_transcript_jobs()
    assert new_server.transcript is True and settings(home)["env"] == native
