"""The capture policy carries the Full-transcript traces opt-in (FB-2166).

Samar Verma (FB-2191 owner, 2026-12-24): the plugin's opt-in is the person's consent, so
``capture_policy()`` and ``ack()`` carry ``transcript``. An older server forbids unknown keys
(``extra="forbid"``: 422, even for ``"transcript": false``), so the key is sent only when it is
true; a 422 then is a clear refusal, never a silent fallback. The early return compares the
transcript flag too (missing counts as false), the undo after an off that landed during enable
puts the previous flag back, and disable ends with it false.
"""

from __future__ import annotations

import pytest

from capture_server import PATCH_KEYS, CaptureServer
from test_forgebench_otel import data, enable, home, otel, save_option, settings  # noqa: F401

@pytest.fixture(params=[True, False], ids=["new-server", "old-server"])
def any_server(request):
    fake = CaptureServer(request.param)
    yield fake
    fake.httpd.shutdown()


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


def _transcript_option(home, on: bool) -> None:
    save_option(home, otel.TRANSCRIPT_OPTION, on)


def test_with_the_option_off_no_request_carries_the_key(home, data, any_server, capsys):
    """Option off: the PATCH and every ack are what develop sends, so an older server works."""
    assert enable(any_server, capsys) == 0
    assert any_server.mode == "both" and any_server.transcript is False
    sent = any_server.bodies("PATCH") + any_server.bodies("POST")
    assert sent and all("transcript" not in body for body in sent)
    assert all(set(body) <= PATCH_KEYS for body in any_server.bodies("PATCH"))


def test_an_older_server_refuses_the_option_on_with_a_clear_message(home, data, old_server, capsys):
    _transcript_option(home, True)
    assert enable(old_server, capsys) == 2
    err = capsys.readouterr().err
    assert "this server doesn't support transcript traces yet" in err
    assert old_server.mode == "local"  # nothing changed on the server
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})  # nor here
    assert [b["transcript"] for b in old_server.bodies("PATCH")] == [True]  # no silent retry without it


def test_the_option_on_sends_transcript_true_in_the_patch_and_the_ack(home, data, new_server, capsys):
    _transcript_option(home, True)
    assert enable(new_server, capsys) == 0
    assert (new_server.mode, new_server.transcript) == ("both", True)
    assert new_server.bodies("PATCH")[-1]["transcript"] is True
    assert new_server.bodies("POST")[-1] == {**new_server.bodies("POST")[-1], "status": "applied", "transcript": True}


def test_telemetry_already_on_then_the_option_on_and_off_again(home, data, new_server, capsys):
    """The early return compared only the mode: someone with telemetry on never got the flag set
    (or unset later)."""
    assert enable(new_server, capsys) == 0
    assert (new_server.mode, new_server.transcript) == ("both", False)
    patches = len(new_server.bodies("PATCH"))
    _transcript_option(home, True)
    assert enable(new_server, capsys) == 0
    assert len(new_server.bodies("PATCH")) == patches + 1
    assert new_server.bodies("PATCH")[-1]["transcript"] is True and new_server.transcript is True
    _transcript_option(home, False)
    assert enable(new_server, capsys) == 0
    assert len(new_server.bodies("PATCH")) == patches + 2
    assert "transcript" not in new_server.bodies("PATCH")[-1] and new_server.transcript is False
    assert "transcript" not in new_server.bodies("POST")[-1]
    assert enable(new_server, capsys) == 0  # nothing to change now: no PATCH
    assert len(new_server.bodies("PATCH")) == patches + 2


def test_a_missing_transcript_in_the_answer_counts_as_false(home, old_server):
    """An older server's ``effective`` has no ``transcript``: same mode and option off returns
    early; option on asks (and the 422 refuses)."""
    old_server.mode = "otel"
    assert otel.capture_policy(old_server.url, "sk_good", "otel", "dev-1")[0] == old_server.revision
    assert old_server.bodies("PATCH") == []
    with pytest.raises(otel.Refused, match="doesn't support transcript traces"):
        otel.capture_policy(old_server.url, "sk_good", "otel", "dev-1", True)


def test_traces_off_never_asks_for_transcript(home, data, new_server, capsys):
    """The hook sends only with traces on: the flag follows that, not the option alone."""
    _transcript_option(home, True)
    assert enable(new_server, capsys, traces="off") == 0
    assert new_server.transcript is False
    assert all("transcript" not in b for b in new_server.bodies("PATCH") + new_server.bodies("POST"))


def test_a_workspace_policy_that_keeps_it_off_is_a_conflict(home, data, capsys):
    fake = CaptureServer(True, override=True)
    try:
        _transcript_option(home, True)
        assert enable(fake, capsys) == 2
        assert "overrides this choice" in capsys.readouterr().err
        assert fake.bodies("POST")[-1]["status"] == "conflict" and fake.bodies("POST")[-1]["transcript"] is True
        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in settings(home).get("env", {})
    finally:
        fake.httpd.shutdown()


def test_disable_ends_with_transcript_false(home, data, new_server, capsys):
    _transcript_option(home, True)
    assert enable(new_server, capsys) == 0
    assert new_server.transcript is True
    assert otel.main(["disable"]) == 0
    assert (new_server.mode, new_server.transcript) == ("local", False)
    assert "transcript" not in new_server.bodies("PATCH")[-1]


@pytest.mark.parametrize("before", [("otel", False), ("otel", True), ("off", False)])
def test_an_off_during_enable_puts_the_previous_mode_and_flag_back(home, data, new_server, capsys, monkeypatch,
                                                                   before):
    """StayedOff: the off landed after the capture-policy change; the undo restores both."""
    new_server.mode, new_server.transcript = before
    _transcript_option(home, not before[1])  # enable asks for the other flag
    otel.save_telemetry_setting(True)
    real = otel.capture_policy

    def off_lands_during_the_patch(*args, **kwargs):
        result = real(*args, **kwargs)
        monkeypatch.setattr(otel, "capture_policy", real)
        otel.save_telemetry_setting(False)
        return result

    monkeypatch.setattr(otel, "capture_policy", off_lands_during_the_patch)
    assert enable(new_server, capsys) == 2
    assert (new_server.mode, new_server.transcript) == before
    undo = new_server.bodies("PATCH")[-1]
    assert undo["mode"] == before[0] and undo.get("transcript", False) is before[1]
    assert new_server.bodies("POST")[-1].get("transcript", False) is before[1]
