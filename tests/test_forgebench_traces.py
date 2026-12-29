"""Tests for ``scripts/forgebench_traces.py``: the Stop/SessionEnd trace hook (FB-2166).

Covers: deterministic, byte-identical bodies; resends from the outbox; held async turns,
fork de-duplication, continuation across Stop firings, thinking and skills (on the parity
fixtures in tests/langfuse_parity/); the sender against a loopback fake server (200,
200 + rejectedSpans, 401, 413, 429, 5xx, timeout, stash then resend); the on/off gate; the
hook returning at once and detaching (POSIX, as a subprocess) and the Windows branch (mocked).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
SCRIPT = SCRIPTS / "forgebench_traces.py"
SHIM = HERE / "managed_shim.py"  # the managed settings folder, for a script run as a hook
PARITY = HERE / "langfuse_parity"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HERE))

import forgebench_traces as traces  # noqa: E402
from test_langfuse_parity import run_scenario  # noqa: E402

posix_only = pytest.mark.skipif(os.name == "nt", reason="double fork is POSIX")
OTLP = "/v1/telemetry/otlp"


# --------------------------------------------------------------------------- fixtures


class FakeServer:
    """Records every POST; answers from a script of (status, body | "sleep:<s>")."""

    def __init__(self):
        self.requests: list[dict] = []
        self.script: list[tuple[int, object]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                status, answer = fake.script.pop(0) if fake.script else (200, {})
                if isinstance(answer, str) and answer.startswith("sleep:"):
                    time.sleep(float(answer.split(":")[1]))
                    answer = {}
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.endpoint = self.url + OTLP + "/v1/traces"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.httpd.shutdown()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(tmp_path / "state"))
    # The plugin takes no override for the managed settings folder (a repository could set one).
    monkeypatch.setattr(traces.otel.rules, "system_managed_dir", lambda: tmp_path / "managed")
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "true")
    for name in traces.NATIVE_PROCESS_KEYS:  # this test process is not a Claude Code session
        monkeypatch.delenv(name, raising=False)
    # A session started with the hook's settings: prompt logging on, the settings' endpoint
    # (write_settings sets the endpoint; monkeypatch restores both afterwards).
    monkeypatch.setenv("OTEL_LOG_USER_PROMPTS", "1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "unset")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "")  # write_settings: this edition's URL
    traces._log = None
    return tmp_path


def write_settings(home: Path, url: str, traces_on: bool = True, transcript: bool = True, consent: bool = True,
                   **extra) -> dict:
    """Claude Code settings with the plugin's exporter; this session's env to match, and (with
    ``consent``) a consent watermark at the epoch, so the fixtures' turns count as after consent."""
    env = traces.otel.apply_env({}, url, "sk_good", "dev@example.com", "dev-1", traces_on, transcript)
    value = {"env": env, **extra}
    (home / "claude").mkdir(parents=True, exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps(value))
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = env["OTEL_EXPORTER_OTLP_ENDPOINT"]
    os.environ["CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"] = url  # the exporter is this edition's
    if consent and not traces.consent_path().exists():
        traces.private_dir(traces.traces_dir())
        traces.otel.write_json(traces.consent_path(), {"not_before": 0})
    return value


def simple_transcript(tmp_path: Path) -> Path:
    shutil.copytree(PARITY / "fixtures" / "upstream" / "simple_turn", tmp_path / "simple")
    return tmp_path / "simple" / "transcript.jsonl"


def payload(transcript: Path, event: str = "Stop", session: str = "session-simple") -> dict:
    return {"session_id": session, "transcript_path": str(transcript), "hook_event_name": event}


def no_sleep(_):
    pass


# --------------------------------------------------------------------------- determinism


def _bodies(name: str, workdir: Path) -> list[bytes]:
    spans = [s for f in run_scenario(name, workdir) for s in f]
    return traces.batches(spans, traces.resource_attributes("dev-1", "s"))


@pytest.mark.parametrize("name", ["workflow_subagents", "staged_continuation", "nested_subagents"])
def test_two_runs_give_byte_identical_bodies(name, tmp_path):
    first, second = _bodies(name, tmp_path / "a"), _bodies(name, tmp_path / "b")
    assert first and first == second


def test_span_ids_are_unique_and_never_the_phantom(tmp_path):
    for name in ("workflow_subagents", "observation_levels", "nested_subagents"):
        spans = [s for f in run_scenario(name, tmp_path / name) for s in f]
        ids = [s["spanId"] for s in spans]
        assert len(set(ids)) == len(ids)
        roots = [s for s in spans if s["name"] == "Conversational Turn"]
        assert all(r["parentSpanId"] not in ids for r in roots)  # carrier parent is never exported


def test_lost_state_resends_the_same_span_ids(tmp_path):
    """State lost (fresh state dir, same transcript): the same spans come out with the same ids,
    so the server sees an identical resend, not a conflicting one."""
    a = [s for f in run_scenario("tool_turn", tmp_path / "a", state=tmp_path / "s1") for s in f]
    b = [s for f in run_scenario("tool_turn", tmp_path / "b", state=tmp_path / "s2") for s in f]
    assert json.dumps(a) == json.dumps(b)


# --------------------------------------------------------------------------- transcript behaviour


def test_async_subagent_turn_is_held_until_session_end(tmp_path):
    stop, end = run_scenario("async_agent_deferred", tmp_path)
    assert stop == [] and any(s["name"].startswith("Subagent:") for s in end)


def test_queued_notification_holds_the_turn_until_delivered(tmp_path):
    firings = run_scenario("staged_async_delivery", tmp_path)
    assert firings[0] == [] and firings[1] and firings[2] == [] and firings[3] == []


def test_fork_skips_copied_turns_and_continues_numbering(tmp_path):
    spans = [s for f in run_scenario("fork_session", tmp_path) for s in f]
    roots = [s for s in spans if s["name"] == "Conversational Turn"]
    assert len(roots) == 1
    attrs = {a["key"]: a["value"] for a in roots[0]["attributes"]}
    assert attrs["langfuse.observation.metadata.turn_number"] == {"intValue": "3"}


def test_continuation_attaches_later_children_to_the_exported_root(tmp_path):
    firings = run_scenario("staged_continuation", tmp_path)
    first_ids = {s["spanId"] for s in firings[0]}
    root = next(s for s in firings[0] if s["name"] == "Conversational Turn")
    later = firings[1]
    assert later and not [s for s in later if s["name"] == "Conversational Turn" and s["traceId"] == root["traceId"]]
    same_trace = [s for s in later if s["traceId"] == root["traceId"]]
    assert same_trace and all(s["parentSpanId"] == root["spanId"] for s in same_trace)
    assert root["spanId"] in first_ids


def test_thinking_and_skills_are_kept(tmp_path):
    spans = [s for f in run_scenario("thinking_turn", tmp_path / "t") for s in f]
    outputs = [a["value"]["stringValue"] for s in spans for a in s["attributes"] if a["key"] == "langfuse.observation.output"]
    assert any('"thinking": [{"type": "thinking", "content": "Found it."}]' in o for o in outputs)
    skill = [s for f in run_scenario("skill_turn", tmp_path / "s") for s in f]
    tags = [tuple(v["stringValue"] for v in a["value"]["arrayValue"]["values"])
            for s in skill for a in s["attributes"] if a["key"] == "langfuse.trace.tags"]
    assert ("claude-code", "skill:pdf") in tags and ("claude-code", "skill:review") in tags


# --------------------------------------------------------------------------- batching


def test_batches_split_by_span_count_and_size(monkeypatch, tmp_path):
    spans = [s for f in run_scenario("workflow_subagents", tmp_path) for s in f]
    resource = traces.resource_attributes("d", "s")
    monkeypatch.setattr(traces, "MAX_BATCH_SPANS", 4)
    bodies = traces.batches(spans, resource)
    sent = [json.loads(b)["resourceSpans"][0]["scopeSpans"][0]["spans"] for b in bodies]
    assert [len(x) for x in sent] == [4, 4, 4, 1] and [s for x in sent for s in x] == spans
    monkeypatch.setattr(traces, "MAX_BATCH_SPANS", 500)
    biggest = max(len(json.dumps(s)) for s in spans)
    monkeypatch.setattr(traces, "MAX_BATCH_BYTES", biggest + 3000)
    bodies = traces.batches(spans, resource)
    assert len(bodies) > 1 and all(len(b) <= biggest + 3000 or len(json.loads(b)["resourceSpans"][0]["scopeSpans"][0]["spans"]) == 1
                                   for b in bodies)
    assert [s for b in bodies for s in json.loads(b)["resourceSpans"][0]["scopeSpans"][0]["spans"]] == spans


# --------------------------------------------------------------------------- sender


def test_post_200_and_headers(server):
    outcome = traces.post(server.endpoint, "sk_good", "dev-1", b'{"resourceSpans":[]}')
    assert outcome[:2] == ("sent", "")
    req = server.requests[0]
    assert req["path"] == OTLP + "/v1/traces"
    assert req["headers"]["authorization"] == "Bearer sk_good"
    assert req["headers"]["x-forgebench-device-id"] == "dev-1"
    assert req["headers"]["content-type"] == "application/json"
    assert req["headers"]["x-forgebench-source"] == "claude-code-hook"  # the receiver's hook cap while reading


def test_post_200_with_rejected_spans_is_reported_not_retried(server):
    server.script = [(200, {"partialSuccess": {"rejectedSpans": "3", "errorMessage": "span id conflict"}})]
    assert traces.post(server.endpoint, "k", "d", b"{}")[:2] == ("sent", "3 span(s) rejected")


@pytest.mark.parametrize("status, outcome", [(401, "hold"), (400, "drop"), (422, "drop"), (403, "drop"), (409, "drop"), (413, "drop"),
                                             (429, "retry"), (500, "retry"), (503, "retry"),
                                             (404, "retry"), (405, "retry"), (408, "retry"), (425, "retry")])
def test_post_errors(server, status, outcome):
    """404/405/408/425 are retried (bounded): the plugin may ship before the server has the route."""
    server.script = [(status, {"detail": "nope"})]
    got, detail = traces.post(server.endpoint, "k", "d", b"{}")[:2]
    assert got == outcome and detail == f"HTTP {status}"  # status only: no server text in the log


def test_post_timeout_and_unreachable_are_offline(server, monkeypatch):
    server.script = [(200, "sleep:1.5")]
    monkeypatch.setattr(traces, "POST_TIMEOUT", 0.3)
    assert traces.post(server.endpoint, "k", "d", b"{}").outcome == "offline"
    assert traces.post("http://127.0.0.1:9/v1/telemetry/otlp/v1/traces", "k", "d", b"{}").outcome == "offline"


def test_retry_backs_off_then_succeeds(server):
    server.script = [(503, {}), (429, {}), (200, {})]
    waits = []
    assert traces.send_with_retry(server.endpoint, "k", "d", b"{}", sleep=waits.append)[:2] == ("sent", "")
    assert waits == list(traces.BACKOFF) and len(server.requests) == 3


def test_stash_then_resend_byte_identical(home, server):
    endpoint = server.endpoint
    bodies = [b'{"a":1}', b'{"b":"\xc3\xa9"}']
    for body in bodies:
        traces.stash(traces.outbox_dir(endpoint, "k"), body)
    server.script = [(503, {})] * 3  # first batch fails all tries; 503 = busy: the rest wait too
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 0
    assert len(traces._batch_files(traces.outbox_dir(endpoint, "k"))) == 2
    assert [r["body"] for r in server.requests] == [bodies[0]] * 3
    server.requests.clear()
    later = time.time() + 3600  # after its back-off: resent as stashed
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=later) == 2
    assert [r["body"] for r in server.requests] == bodies
    assert not traces._batch_files(traces.outbox_dir(endpoint, "k"))


@pytest.mark.parametrize("status", [400, 413, 422])
def test_refused_batches_are_dropped_and_logged_once(home, server, status):
    endpoint = server.endpoint
    traces.stash(traces.outbox_dir(endpoint, "k"), b"{}")
    server.script = [(status, {"detail": "bad"})]
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 1
    assert len(server.requests) == 1 and not traces._batch_files(traces.outbox_dir(endpoint, "k"))
    log = (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert log.count(f"refused, not resent: HTTP {status}") == 1 and "Bearer" not in log


def test_a_refused_key_keeps_the_batches(home, server):
    """401: the key may be valid again. The batches wait, untried after the first, and go out
    byte for byte once the same key is accepted; still bounded by the outbox age."""
    endpoint = server.endpoint
    bodies = [b'{"a":1}', b'{"b":2}']
    for body in bodies:
        traces.stash(traces.outbox_dir(endpoint, "k"), body)
    server.script = [(401, {"detail": "bad key"})]
    waits = []
    assert traces.drain(endpoint, "k", "d", sleep=waits.append) == 0
    assert len(server.requests) == 1 and waits == []  # no retry loop on 401, the rest not tried
    assert len(traces._batch_files(traces.outbox_dir(endpoint, "k"))) == 2
    log = (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert "reporting key was refused (HTTP 401" in log and "Bearer" not in log
    server.requests.clear()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 2
    assert [r["body"] for r in server.requests] == bodies
    held = traces.stash(traces.outbox_dir(endpoint, "k"), b"{}")
    os.utime(held, (0, 0))  # older than OUTBOX_MAX_AGE: dropped, never sent
    server.requests.clear()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 0 and server.requests == []


def test_outbox_is_per_endpoint_and_key_and_pruned(home):
    a, b = traces.outbox_dir("https://a.example/x", "k"), traces.outbox_dir("https://b.example/x", "k")
    assert a != b and traces.outbox_dir("https://a.example/x", "k2") != a
    assert "k" not in a.name and len(a.name) == 24  # a fingerprint, never the key
    old = traces.stash(a, b"{}")
    os.utime(old, (0, 0))
    for _ in range(3):
        traces.stash(a, b"{}")
    original = traces.OUTBOX_MAX_FILES
    traces.OUTBOX_MAX_FILES = 2
    try:
        traces.prune(a)
    finally:
        traces.OUTBOX_MAX_FILES = original
    assert len(traces._batch_files(a)) == 2 and not old.exists()


# --------------------------------------------------------------------------- gate and worker


def test_gate(home, server, monkeypatch):
    assert traces.traces_target() is None  # no settings
    write_settings(home, server.url)
    endpoint, key, device = traces.traces_target()
    assert endpoint == server.url + "/v1/telemetry/otlp/v1/traces" and key == "sk_good" and device
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "false")
    assert traces.traces_target() is None
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    write_settings(home, server.url, traces_on=False)
    assert traces.traces_target() is None  # trace capture off: usage only
    value = write_settings(home, server.url)
    value["env"].update({"CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1", "OTEL_TRACES_EXPORTER": "otlp"})
    (home / "claude" / "settings.json").write_text(json.dumps(value))
    assert traces.traces_target() is None  # Claude Code exports traces itself: never twice
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"telemetry": False}}})
    assert traces.traces_target() is None  # switched off in the settings file
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    assert traces.traces_target() is None  # Full-transcript traces saved off
    write_settings(home, server.url, pluginConfigs={"forgebench@x": {"options": {"transcript_traces": False}}})
    assert traces.traces_target() is None  # no own entry: an unknown marketplace's off counts (fail closed)
    write_settings(home, server.url, pluginConfigs={
        "forgebench@x": {"options": {"forgebench_url": "https://other.example.test", "transcript_traces": False}},
        "forgebench@forgebench": {"options": {"forgebench_url": server.url, "transcript_traces": True}},
    })
    assert traces.traces_target() is not None  # this copy owns the exporter and opts in
    write_settings(home, server.url)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "false")
    assert traces.traces_target() is None  # Full-transcript traces off: FB-911 native traces only
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES")
    assert traces.traces_target() is None  # off by default
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "true")
    write_settings(home, server.url, transcript=False)
    assert traces.traces_target() is None  # settings still on native traces (not switched yet)
    write_settings(home, server.url)
    assert traces.traces_target() is not None
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    assert traces.traces_target() is None  # this session started with native trace export on
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "none")
    monkeypatch.setenv("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "1")
    assert traces.traces_target() is None
    monkeypatch.delenv("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA")
    assert traces.traces_target() is not None
    (home / "claude" / "settings.json").write_text(json.dumps({"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://other/otlp"}}))
    assert traces.traces_target() is None  # not Forgebench's exporter


def test_no_key_is_logged_and_skipped(home, server):
    value = write_settings(home, server.url)
    value["env"].pop("OTEL_EXPORTER_OTLP_HEADERS")
    (home / "claude" / "settings.json").write_text(json.dumps(value))
    assert traces.traces_target() is None
    assert "no reporting key" in (traces.traces_dir() / "forgebench_traces.log").read_text()


def test_worker_sends_a_turn_then_nothing_new(home, server, tmp_path):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    assert traces.run(payload(transcript), sleep=no_sleep) == 1
    body = json.loads(server.requests[0]["body"])
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert [s["name"] for s in spans] == ["LLM Call", "Conversational Turn"]
    resource = {a["key"]: a["value"]["stringValue"] for a in body["resourceSpans"][0]["resource"]["attributes"]}
    assert resource["forgebench.source"] == "claude-code-hook" and resource["session.id"] == "session-simple"
    assert resource["forgebench.device.id"] == server.requests[0]["headers"]["x-forgebench-device-id"]
    assert traces.run(payload(transcript, "SessionEnd"), sleep=no_sleep) == 0  # offset: nothing new
    assert len(server.requests) == 1


def test_worker_stashes_when_the_server_is_down_and_resends_next_firing(home, server, tmp_path, monkeypatch):
    monkeypatch.setattr(traces, "ATTEMPT_BACKOFF", 0)  # the next firing may try it again at once
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    server.script = [(502, {})] * 3
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    first = server.requests[0]["body"]
    assert traces.run(payload(transcript, "SessionEnd"), sleep=no_sleep) == 1
    assert server.requests[-1]["body"] == first  # byte for byte


def test_session_lock_timeout_skips_without_failing(home, server, tmp_path, monkeypatch):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    monkeypatch.setattr(traces, "SESSION_LOCK_TIMEOUT", 0.2)
    lock = traces.traces_dir() / "locks" / f"session-{traces._session_tag('session-simple')}.lock"
    with traces.file_lock(lock, 1):
        traces.safe_run(payload(transcript))  # held elsewhere: skipped, logged, no exception
    assert "skipped this firing" in (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert server.requests == []


def test_bad_payloads_never_fail(home, server):
    write_settings(home, server.url)
    for raw in ({}, {"session_id": "x"}, {"session_id": "x", "transcript_path": "/nope.jsonl"}):
        traces.safe_run(raw)
    assert traces.parse_payload(b"not json") == {} and traces.parse_payload(b"[1]") == {}
    assert traces.main(["unknown"]) == 0


# --------------------------------------------------------------------------- hook process


def _hook_env(home: Path, telemetry: str = "true", transcript: str = "true") -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_PLUGIN_OPTION_", "FORGEBENCH_"))
           and k not in traces.NATIVE_PROCESS_KEYS}  # keeps the session's OTEL_* from write_settings
    env.update({"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / "claude"),
                "FORGEBENCH_STATE_DIR": str(home / "state"), "CLAUDE_PLUGIN_OPTION_TELEMETRY": telemetry,
                "CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES": transcript,
                "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": os.environ.get("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", ""),
                "TEST_MANAGED_DIR": str(home / "managed")})
    return env


@posix_only
def test_hook_returns_at_once_and_the_detached_worker_sends(home, server, tmp_path):
    write_settings(home, server.url)
    server.script = [(200, "sleep:2")]  # a slow server must not hold the hook
    transcript = simple_transcript(tmp_path)
    start = time.monotonic()
    proc = subprocess.run([sys.executable, str(SHIM), str(SCRIPT), "hook"], input=json.dumps(payload(transcript)).encode(),
                          env=_hook_env(home), capture_output=True, timeout=20)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0 and proc.stdout == b"" and proc.stderr == b""
    assert elapsed < 1.0, elapsed
    deadline = time.monotonic() + 15
    while not server.requests and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.requests and json.loads(server.requests[0]["body"])["resourceSpans"]


@posix_only
@pytest.mark.parametrize("telemetry, transcript", [("false", "true"), ("true", "false")])
def test_hook_with_telemetry_or_transcript_off_starts_nothing(home, server, tmp_path, telemetry, transcript):
    write_settings(home, server.url, consent=False)
    transcript_path = simple_transcript(tmp_path)
    proc = subprocess.run([sys.executable, str(SHIM), str(SCRIPT), "hook"], input=json.dumps(payload(transcript_path)).encode(),
                          env=_hook_env(home, telemetry, transcript), capture_output=True, timeout=20)
    assert proc.returncode == 0 and proc.stdout == b""
    time.sleep(0.5)
    assert server.requests == [] and not (home / "state" / "claude-traces").exists()


def test_copilot_without_arguments_is_quiet(home, monkeypatch):
    """``home``: main drops project variables first, which reads the managed settings folder (the
    test's own, never the machine's)."""
    monkeypatch.setenv("COPILOT_HOOK_DIR", "/x")
    assert traces.main([]) == 0


# --------------------------------------------------------------------------- Windows branch (mocked)


def test_windows_hook_spawns_a_detached_worker(home, monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, args, **kwargs):
            seen["args"], seen["kwargs"] = args, kwargs

    monkeypatch.setattr(traces, "is_windows", lambda: True)
    monkeypatch.setattr(traces, "read_payload_windows", lambda: b'{"session_id": "s"}')
    monkeypatch.setattr(traces.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(traces.launcher, "detach", lambda: pytest.fail("no fork on Windows"))
    assert traces.hook_main() == 0
    args, kwargs = seen["args"], seen["kwargs"]
    assert args[:3] == [sys.executable, str(SCRIPT), "worker"]
    assert kwargs["creationflags"] & 0x00000008 and kwargs["creationflags"] & 0x00000200
    assert kwargs["stdin"] is kwargs["stdout"] is kwargs["stderr"] is subprocess.DEVNULL
    assert Path(args[3]).read_bytes() == b'{"session_id": "s"}'
    got = {}
    monkeypatch.setattr(traces, "safe_run", lambda p: got.setdefault("payload", p))
    assert traces.main(["worker", args[3]]) == 0
    assert got["payload"] == {"session_id": "s"} and not Path(args[3]).exists()


def test_windows_payload_read_is_bounded():
    assert traces.read_payload_windows(io.BytesIO(b'{"a": 1}')) == b'{"a": 1}'
    assert traces.read_payload_windows(io.BytesIO(b"x" * 100), limit=10) == b"x" * 10

    class Blocking:
        def read(self, _):
            time.sleep(5)
            return b"late"

    start = time.monotonic()
    assert traces.read_payload_windows(Blocking(), wait=0.2) == b""
    assert time.monotonic() - start < 1


def test_windows_lock_uses_msvcrt(tmp_path, monkeypatch):
    calls = []

    class FakeMsvcrt:
        LK_NBLCK, LK_UNLCK = 2, 0
        busy = 2

        @classmethod
        def locking(cls, fd, mode, n):
            calls.append(mode)
            if mode == cls.LK_NBLCK and cls.busy:
                cls.busy -= 1
                raise OSError("locked")

    monkeypatch.setattr(traces, "is_windows", lambda: True)
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    with traces.file_lock(tmp_path / "x.lock", 2):
        pass
    assert calls == [2, 2, 2, 0]
    FakeMsvcrt.busy = 10 ** 6
    with pytest.raises(TimeoutError):
        with traces.file_lock(tmp_path / "x.lock", 0.2):
            pass


# --------------------------------------------------------------------------- size limits (FB-2166 1A/3A)


def _history(n: int, size: int, system: bool = False) -> list[dict]:
    messages = [{"role": "system", "content": "be brief"}] if system else []
    for i in range(n):
        messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}:" + "é" * size})
    return messages


def test_trim_history_drops_the_oldest_messages_and_keeps_valid_json():
    messages = _history(20, 2000, system=True)
    text = json.dumps(messages)
    assert len(text) > traces.MAX_FIELD_CHARS  # é is \u00e9: 6 characters each, as sent
    trimmed, dropped = traces.trim_history(text)
    kept = json.loads(trimmed)
    assert len(trimmed) <= traces.MAX_FIELD_CHARS and dropped > 0
    assert kept == [messages[0]] + messages[1 + dropped:]  # system prompt kept, then the newest
    assert trimmed == json.dumps(kept)  # serialised as the SDK serialises
    longer = json.dumps(kept[:1] + [messages[dropped]] + kept[1:])
    assert len(longer) > traces.MAX_FIELD_CHARS  # the fewest messages were dropped
    assert traces.trim_history(text) == (trimmed, dropped)  # deterministic


def test_trim_history_leaves_what_it_cannot_or_need_not_trim():
    small = json.dumps(_history(3, 10))
    assert traces.trim_history(small) == (small, 0)
    for text in ("x" * 70_000, json.dumps({"role": "user", "content": "x" * 70_000})):
        assert traces.trim_history(text) == (text, 0)  # not a history: the receiver's rule applies


def _span(kind: str, value: str, extra: list | None = None) -> dict:
    return {"traceId": "0" * 31 + "1", "spanId": "0" * 15 + "1", "name": "LLM Call", "kind": 1,
            "attributes": [{"key": "langfuse.observation.type", "value": {"stringValue": kind}},
                           {"key": "langfuse.observation.input", "value": {"stringValue": value}},
                           *(extra or [])], "status": {}, "flags": 256}


def test_prepare_span_trims_generation_history_and_marks_it():
    text = json.dumps(_history(40, 3000))
    span = traces.prepare_span(_span("generation", text))
    attrs = {a["key"]: a["value"] for a in span["attributes"]}
    dropped = int(attrs["langfuse.observation.metadata.history_trimmed"]["intValue"])
    assert dropped > 0 and json.loads(attrs["langfuse.observation.input"]["stringValue"]) == _history(40, 3000)[dropped:]
    assert span["attributes"][-1]["key"] == "langfuse.observation.metadata.history_trimmed"
    tool = traces.prepare_span(_span("tool", text))  # only a generation's history is trimmed
    assert tool["attributes"][1]["value"]["stringValue"] == text and len(tool["attributes"]) == 2


def test_prepare_span_never_sends_local_path_metadata():
    keys = ["cwd", "project", "git_branch", "transcript_path", "subagent_transcript_path", "tool_name"]
    extra = [{"key": "langfuse.observation.metadata." + k, "value": {"stringValue": "/Users/x"}} for k in keys]
    span = traces.prepare_span(_span("span", "{}", extra))
    assert [a["key"] for a in span["attributes"]][2:] == ["langfuse.observation.metadata.tool_name"]


def test_parity_scenarios_send_no_local_path_metadata(tmp_path):
    for name in ("tool_turn", "nested_subagents", "simple_turn__attached_traceparent"):
        spans = [s for f in run_scenario(name, tmp_path / name) for s in f]
        keys = {a["key"] for s in spans for a in s["attributes"]}
        assert not {k for k in keys if k.startswith(traces.METADATA_PREFIX)
                    and k[len(traces.METADATA_PREFIX):] in traces.DROPPED_METADATA}
        assert "/repo" not in json.dumps(spans)


def test_batches_never_exceed_the_request_caps(home, monkeypatch):
    assert traces.MAX_BATCH_SPANS == 500 and traces.MAX_BATCH_BYTES == 4 * 1024 * 1024
    resource = traces.resource_attributes("d", "s")
    spans = [_span("span", f"{i}:" + "x" * 9000) for i in range(1200)]  # ~11 MB, 1200 spans
    bodies = traces.batches(spans, resource)
    counts = [len(json.loads(b)["resourceSpans"][0]["scopeSpans"][0]["spans"]) for b in bodies]
    assert all(len(b) <= traces.MAX_BATCH_BYTES for b in bodies) and all(c <= 500 for c in counts)
    assert sum(counts) == 1200
    monkeypatch.setattr(traces, "MAX_BATCH_BYTES", 5000)
    small = [_span("span", "a"), _span("span", "x" * 6000), _span("span", "b")]
    bodies = traces.batches(small, resource)  # the oversized one is left out, never sent
    sent = [s for b in bodies for s in json.loads(b)["resourceSpans"][0]["scopeSpans"][0]["spans"]]
    assert [s["attributes"][1]["value"]["stringValue"] for s in sent] == ["a", "b"]
    assert all(len(b) <= 5000 for b in bodies)
    assert "left out" in (traces.traces_dir() / "forgebench_traces.log").read_text()


# --------------------------------------------------------------------------- FB-2166 review round: consent (B1)


def iso(when: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when)) + f".{int(when * 1000) % 1000:03d}Z"


def append_turn(transcript: Path, n: int, when: float, session: str = "session-simple") -> None:
    """One complete turn (prompt + reply) that started at ``when``."""
    rows = [
        {"type": "user", "timestamp": iso(when), "sessionId": session, "uuid": f"user-new-{n}",
         "message": {"role": "user", "content": f"Prompt {n}."}},
        {"type": "assistant", "timestamp": iso(when + 1), "sessionId": session, "uuid": f"assistant-new-{n}",
         "requestId": f"req-new-{n}", "message": {"id": f"msg-new-{n}", "role": "assistant", "model": "claude-test",
                                                   "content": [{"type": "text", "text": f"Reply {n}."}],
                                                   "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(r) + "\n" for r in rows))


def sent_prompts(server) -> list[str]:
    """The root input of every turn the server received, in order."""
    out = []
    for request in server.requests:
        for span in json.loads(request["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"]:
            if span["name"] == "Conversational Turn":
                attrs = {a["key"]: a["value"] for a in span["attributes"]}
                out.append(json.loads(attrs["langfuse.observation.input"]["stringValue"])["content"])
    return out


def test_backlog_from_before_consent_is_never_sent(home, server, tmp_path):
    """No consent record (consent given in a way this machine did not see): only turns from now
    on. The backlog is consumed (state advances), so it is not sent later either."""
    write_settings(home, server.url, consent=False)
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 600)
    assert traces.run(payload(transcript), sleep=no_sleep) == 0
    assert server.requests == []
    assert "not_before" in json.loads(traces.consent_path().read_text())
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]


def test_traces_on_mid_session_sends_only_later_turns(home, server, tmp_path):
    """Scenario 1: usage only, 2 turns, then Full-transcript traces switched on (the settings
    write moves the watermark): the next Stop sends only turns that started afterwards."""
    url = server.url
    write_settings(home, url, consent=False, transcript=False)
    settings_path = home / "claude" / "settings.json"
    before = traces.otel.env_of(json.loads(settings_path.read_text()))
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 60)
    after = traces.otel.with_trace_mode(before, True)
    settings_path.write_text(json.dumps({"env": after}))
    traces.otel.trace_hook_switched(before, after)  # what enable / traces on / session start do
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]


def test_turns_from_while_it_was_off_are_never_sent(home, server, tmp_path, monkeypatch):
    """Scenario 3: on (turn 1 sent), switched off in /config (saved), turn 2 at whose Stop the
    gate is closed, switched on again, turn 3: only turns 1 and 3 ever leave."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello."]
    settings = json.loads((home / "claude" / "settings.json").read_text())
    settings["pluginConfigs"] = {"forgebench@forgebench": {"options": {"transcript_traces": False}}}
    (home / "claude" / "settings.json").write_text(json.dumps(settings))
    append_turn(transcript, 2, time.time() - 1)
    assert traces.run(payload(transcript), sleep=no_sleep) == 0  # closed: nothing read
    settings["pluginConfigs"] = {"forgebench@forgebench": {"options": {"transcript_traces": True}}}
    (home / "claude" / "settings.json").write_text(json.dumps(settings))
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]


def test_a_session_that_exported_natively_never_resends_its_history(home, server, tmp_path, monkeypatch):
    """Scenario 2: the session ran with Claude Code's own trace export (hook silent for it);
    resumed later with the hook on, its earlier turns are not sent. Other sessions are not held
    back by that session's watermark."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    other = tmp_path / "other.jsonl"
    append_turn(other, 1, time.time() - 30, session="session-other")
    append_turn(transcript, 2, time.time() - 30)
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    assert traces.run(payload(transcript), sleep=no_sleep) == 0 and server.requests == []
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "none")  # resumed in a session with the hook on
    traces.run(payload(transcript), sleep=no_sleep)
    assert server.requests == []
    traces.run(payload(other, session="session-other"), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 1."]


def test_resends_after_consent_stay_byte_identical(home, server, tmp_path, monkeypatch):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    shutil.rmtree(traces.traces_dir() / "state", ignore_errors=True)
    traces.run(payload(transcript), sleep=no_sleep)
    shutil.rmtree(traces.traces_dir() / "state")  # state lost: the same turn again
    traces.run(payload(transcript), sleep=no_sleep)
    assert len(server.requests) == 2 and server.requests[0]["body"] == server.requests[1]["body"]


# --------------------------------------------------------------------------- managed settings and session env (H1)


def test_managed_telemetry_or_session_env_closes_the_gate(home, server, monkeypatch):
    write_settings(home, server.url)
    assert traces.gate()[1] == traces.OPEN
    managed = home / "managed" / "managed-settings.json"
    managed.parent.mkdir(parents=True)
    managed.write_text(json.dumps({"env": {"OTEL_LOG_USER_PROMPTS": "false"}}))
    assert traces.gate() == (None, traces.MACHINE)
    managed.write_text(json.dumps({"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://org.example/otlp"}}))
    assert traces.gate() == (None, traces.MACHINE)
    managed.unlink()
    monkeypatch.setenv("OTEL_LOG_USER_PROMPTS", "false")  # this session does not log prompts
    assert traces.gate() == (None, traces.SESSION)
    monkeypatch.setenv("OTEL_LOG_USER_PROMPTS", "1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://elsewhere.example/v1/telemetry/otlp")
    assert traces.gate() == (None, traces.SESSION)


@pytest.mark.parametrize("value", ["console,otlp", "otlp, console", " OTLP "])
def test_exporter_lists_count_as_native(value):
    assert traces.native_traces_in_session({"OTEL_TRACES_EXPORTER": value})
    assert traces.otel.has_native_traces({"OTEL_TRACES_EXPORTER": value})
    assert not traces.native_traces_in_session({"OTEL_TRACES_EXPORTER": "none,console"})


# --------------------------------------------------------------------------- outbox per key (H2), opt-out (M1)


def test_batches_of_another_key_are_deleted_never_sent(home, server):
    endpoint = server.endpoint
    traces.stash(traces.outbox_dir(endpoint, "key-of-a"), b'{"a":1}')
    traces.stash(traces.outbox_dir(endpoint, "key-of-b"), b'{"b":1}')
    assert traces.drain(endpoint, "key-of-b", "d", sleep=no_sleep) == 1
    assert [r["body"] for r in server.requests] == [b'{"b":1}']
    assert all(r["headers"]["authorization"] == "Bearer key-of-b" for r in server.requests)
    assert not traces.outbox_dir(endpoint, "key-of-a").exists()
    assert "of another key, not sent" in (traces.traces_dir() / "forgebench_traces.log").read_text()


def _fill_private_data() -> None:
    for name in traces.PURGED:
        (traces.traces_dir() / name).mkdir(parents=True, exist_ok=True)
        (traces.traces_dir() / name / "x.json").write_text("transcript content")


def test_opt_out_deletes_stored_batches_and_transcript_state(home, server, tmp_path, monkeypatch):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    server.script = [(503, {})] * 3
    traces.run(payload(transcript), sleep=no_sleep)  # a batch stays stashed, the state has rows
    assert (traces.traces_dir() / "outbox").exists() and (traces.traces_dir() / "state").exists()
    _fill_private_data()
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    assert traces.hook_main() == 0  # saved off in /config; the next firing, cheap path: deleted right there
    assert not any((traces.traces_dir() / name).exists() for name in traces.PURGED)
    assert traces.consent_path().exists()
    _fill_private_data()
    write_settings(home, server.url, traces_on=False)  # `traces off`: the worker's gate
    traces.run(payload(transcript), sleep=no_sleep)
    assert not any((traces.traces_dir() / name).exists() for name in traces.PURGED)


def test_traces_off_command_deletes_at_once(home, server):
    value = write_settings(home, server.url)
    _fill_private_data()
    traces.otel.trace_hook_switched(value["env"], traces.otel.with_trace_mode(value["env"], False))
    assert not any((traces.traces_dir() / name).exists() for name in traces.PURGED)


def test_closed_gate_creates_nothing_on_a_machine_that_never_sent(home):
    traces.close_machine()
    traces.run({"session_id": "s"}, sleep=no_sleep)
    assert not traces.traces_dir().exists()


# --------------------------------------------------------------------------- crash safety (M2)


def test_state_is_saved_only_after_the_batch_is_stashed(home, server, tmp_path, monkeypatch):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    real_stash = traces.stash

    def disk_full(directory, body):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(traces, "stash", disk_full)
    traces.safe_run(payload(transcript))
    assert server.requests == []
    monkeypatch.setattr(traces, "stash", real_stash)
    traces.run(payload(transcript), sleep=no_sleep)  # the turn was not lost
    assert sent_prompts(server) == ["Say hello."]


# --------------------------------------------------------------------------- sender: redirects, answers, Retry-After


def _answer(server, status, body=b"{}", headers=None):
    """Make the fake server answer the next POST with exactly this."""
    server.raw = (status, body, headers or {})


@pytest.fixture
def raw_server():
    """Answers every POST with ``fake.raw`` (status, body bytes, headers); records requests,
    including any GET a client would make after following a redirect."""
    fake = type("Raw", (), {})()
    fake.requests, fake.raw = [], (200, b"{}", {})

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            fake.requests.append({"method": self.command, "path": self.path, "body": body,
                                  "headers": {k.lower(): v for k, v in self.headers.items()}})
            status, data, headers = fake.raw if self.path.endswith("/v1/traces") else (200, b"<html>ok</html>", {})
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET = _reply  # noqa: N815

        def log_message(self, *_):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    fake.endpoint = fake.url + OTLP + "/v1/traces"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield fake
    httpd.shutdown()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_never_followed(raw_server, status):
    _answer(raw_server, status, b"", {"Location": raw_server.url + "/elsewhere"})
    result = traces.post(raw_server.endpoint, "sk_secret", "d", b"{}")
    assert result.outcome == "retry" and result.detail == f"HTTP {status}"
    assert len(raw_server.requests) == 1  # the key never went to the Location


@pytest.mark.parametrize("body", [
    b"<html>login</html>", b"", b"[]", b'{"status":"maintenance"}', b'{"partialSuccess":null}',
    b'{"partialSuccess":{"status":"maintenance"}}', b'{"partialSuccess":{"rejectedSpans":true}}',
    b'{"partialSuccess":{"rejectedSpans":-1}}', b'{"partialSuccess":{"rejectedSpans":1.5}}',
    b'{"partialSuccess":{"errorMessage":42}}',
])
def test_a_2xx_without_an_otlp_answer_is_not_sent(raw_server, body):
    _answer(raw_server, 200, body)
    assert traces.post(raw_server.endpoint, "k", "d", b"{}").outcome == "retry"


def test_a_proxy_json_response_keeps_the_batch_until_a_valid_ack(home, raw_server):
    endpoint = raw_server.endpoint
    batch = traces.stash(traces.outbox_dir(endpoint, "k"), b"{}")
    now = time.time()
    _answer(raw_server, 200, b'{"status":"maintenance"}')
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now) == 0
    assert batch.exists()
    _answer(raw_server, 200, b'{"partialSuccess":{"rejectedSpans":"0","errorMessage":"warning"}}')
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now + traces.MAX_RETRY_AFTER + 1) == 1
    assert not batch.exists()


@pytest.mark.parametrize("stage", ["read", "stash", "commit"])
def test_deferred_session_end_survives_transient_io(home, monkeypatch, stage):
    target = ("https://plane.test/v1/traces", "k", "d")
    traces.defer_session_end("s", home / "transcript.jsonl")
    marker, = traces.deferred_dir().glob("*.json")
    calls = []

    def commit():
        calls.append("commit")

    def collect(*args):
        calls.append(args[3])
        return [{"name": "final span"}], commit

    def fail(*args, **kwargs):
        raise OSError(errno.EIO if stage == "read" else errno.ENOSPC, "synthetic failure")

    monkeypatch.setattr(traces, "still_on", lambda: True)
    monkeypatch.setattr(traces, "collect", collect)
    with monkeypatch.context() as failing:
        if stage == "read":
            read_text = Path.read_text
            failing.setattr(Path, "read_text", lambda path, **kw: fail() if path == marker else read_text(path, **kw))
        elif stage == "stash":
            failing.setattr(traces, "stash", fail)
        else:
            failing.setattr(traces, "collect", lambda *args: (collect(*args)[0], fail))
        traces.replay_deferred_ends(None, target)
        assert marker.exists()
    traces.replay_deferred_ends(None, target)
    assert calls[-2:] == [True, "commit"]
    assert not marker.exists()
    batches = traces._batch_files(traces.outbox_dir(*target[:2]))
    assert len(batches) == (2 if stage == "commit" else 1)
    assert len({batch.read_bytes() for batch in batches}) == 1  # a retry after stashing sends the same spans


@pytest.mark.parametrize("stage", ["transcript", "consent-read", "history-read", "state-load", "state-write", "state-replace"])
def test_deferred_end_retries_real_parser_io(home, monkeypatch, stage):
    import builtins

    target = ("https://plane.test/v1/traces", "k", "d")
    session = "session-simple"
    transcript = simple_transcript(home)
    write_settings(home, "https://plane.test")
    hook = traces.load_hook()
    hook.STATE_FILE.write_text("{}")
    traces.defer_session_end(session, transcript)
    marker, = traces.deferred_dir().glob("*.json")
    monkeypatch.setattr(traces, "still_on", lambda: True)

    def fail_if(original, path_check, error):
        def call(path, *args, **kwargs):
            if path_check(path, *args):
                raise OSError(error, "test parser storage failure")
            return original(path, *args, **kwargs)

        return call

    with monkeypatch.context() as failing:
        if stage == "transcript":
            failing.setattr(builtins, "open", fail_if(
                builtins.open, lambda path, *args: path == transcript and args == ("rb",), errno.EIO))
        elif stage in ("consent-read", "history-read"):
            read_text = Path.read_text
            main_reads = 0

            def read_main(path, *args, **kwargs):
                nonlocal main_reads
                if path == transcript:
                    main_reads += 1
                    if main_reads == (1 if stage == "consent-read" else 2):
                        raise OSError(errno.EIO, "test transcript text read failure")
                return read_text(path, *args, **kwargs)

            failing.setattr(Path, "read_text", read_main)
        elif stage == "state-load":
            failing.setattr(Path, "read_text", fail_if(
                Path.read_text, lambda path, *_: path == hook.STATE_FILE, errno.EIO))
        elif stage == "state-write":
            failing.setattr(Path, "write_text", fail_if(
                Path.write_text, lambda path, *_: path == hook.STATE_FILE.with_suffix(".tmp"), errno.ENOSPC))
        else:
            failing.setattr(os, "replace", fail_if(
                os.replace, lambda _, target: target == hook.STATE_FILE, errno.ENOSPC))
        traces.replay_deferred_ends(hook, target)
        assert marker.exists()
        if stage == "state-load":
            after_expiry = marker.stat().st_mtime + traces.OUTBOX_MAX_AGE + 1
            traces.replay_deferred_ends(hook, target, now=after_expiry)
            assert not marker.exists()
            traces.defer_session_end(session, transcript)

    assert json.loads(hook.STATE_FILE.read_text()) == {}
    directory = traces.outbox_dir(*target[:2])
    prior = [p.read_bytes() for p in traces._batch_files(directory)]
    assert len(prior) == (1 if stage in ("state-write", "state-replace") else 0)
    traces.replay_deferred_ends(hook, target)
    assert not marker.exists()
    state, = json.loads(hook.STATE_FILE.read_text()).values()
    assert state["offset"] == transcript.stat().st_size
    batches = traces._batch_files(directory)
    assert len(batches) == len(prior) + 1
    assert len({p.read_bytes() for p in batches}) == 1


def test_a_deferred_session_end_expires_even_if_storage_still_fails(home, monkeypatch):
    traces.defer_session_end("s", home / "transcript.jsonl")
    marker, = traces.deferred_dir().glob("*.json")
    monkeypatch.setattr(traces, "process_session", lambda *args: pytest.fail("replayed an expired marker"))
    traces.replay_deferred_ends(None, ("https://plane.test/v1/traces", "k", "d"),
                                now=marker.stat().st_mtime + traces.OUTBOX_MAX_AGE + 1)
    assert not marker.exists()


def test_retry_after_is_honoured(home, raw_server):
    _answer(raw_server, 503, b"{}", {"Retry-After": "1"})
    waits = []
    traces.send_with_retry(raw_server.endpoint, "k", "d", b"{}", sleep=waits.append)
    assert waits == [1.0, 2.0]  # max(back-off, Retry-After)
    endpoint = raw_server.endpoint
    first = traces.stash(traces.outbox_dir(endpoint, "k"), b'{"a":1}')
    traces.stash(traces.outbox_dir(endpoint, "k"), b'{"b":1}')
    _answer(raw_server, 429, b"{}", {"Retry-After": "900"})
    raw_server.requests.clear()
    now = time.time()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now) == 0
    assert len(raw_server.requests) == 1  # too busy: the rest wait; a long Retry-After is not slept
    meta = traces.load_meta(traces.outbox_dir(endpoint, "k"))
    assert meta[first.name]["next"] == pytest.approx(now + 900) and "attempts" not in meta[first.name]
    raw_server.requests.clear()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now + 60) == 0 and raw_server.requests == []
    _answer(raw_server, 200, b"{}")
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now + 901) == 2


def test_a_poison_batch_does_not_block_later_ones_and_is_dropped_after_max_attempts(home, raw_server, monkeypatch):
    """Each drain sends a new batch while the poison one fails: its failures are its own."""
    endpoint = raw_server.endpoint
    poison = traces.stash(traces.outbox_dir(endpoint, "k"), b'{"poison":1}')
    good = traces.stash(traces.outbox_dir(endpoint, "k"), b'{"good":1}')
    calls = []

    def post(_endpoint, _key, _device, body, timeout=None):
        calls.append(body)
        return traces.Result("retry", "HTTP 500", 500) if body == b'{"poison":1}' else traces.Result("sent", "", 200)

    monkeypatch.setattr(traces, "post", post)
    now = time.time()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now) == 1
    assert not good.exists() and poison.exists()
    for attempt in range(2, traces.MAX_ATTEMPTS + 1):
        now += traces.MAX_RETRY_AFTER + 1
        traces.stash(traces.outbox_dir(endpoint, "k"), b'{"turn":%d}' % attempt)  # a new turn's batch
        traces.drain(endpoint, "k", "d", sleep=no_sleep, now=now)
    assert not poison.exists()
    assert f"dropped after {traces.MAX_ATTEMPTS} attempts" in (traces.traces_dir() / "forgebench_traces.log").read_text()


@pytest.mark.parametrize("failure", [traces.Result("retry", "HTTP 502", 502), traces.Result("retry", "HTTP 302", 302),
                                     traces.Result("retry", "HTTP 200 without an OTLP answer", 200),
                                     traces.Result("retry", "HTTP 404", 404)])
def test_a_long_outage_keeps_the_outbox_up_to_the_age_bound(home, monkeypatch, failure):
    """Opus E10 / Sonnet L3: 3 h of a server-wide failure with a Stop every 5 minutes: every
    batch is kept (nothing got through, so no attempt counts) until OUTBOX_MAX_AGE."""
    endpoint, key = "https://x.example/v1/telemetry/otlp/v1/traces", "k"
    directory = traces.outbox_dir(endpoint, key)
    for i in range(5):
        traces.stash(directory, b'{"n":%d}' % i)
    tries = []
    monkeypatch.setattr(traces, "post", lambda *a, **k: tries.append(1) or failure)
    now = time.time()
    traces.drain(endpoint, key, "d", sleep=no_sleep, now=now)
    assert len(traces.load_meta(directory)) == traces.PROBE_FAILURES  # a probe, not the whole outbox
    for minute in range(5, 3 * 60, 5):
        traces.drain(endpoint, key, "d", sleep=no_sleep, now=now + minute * 60)
    assert len(traces._batch_files(directory)) == 5
    assert all("attempts" not in v for v in traces.load_meta(directory).values())
    traces.drain(endpoint, key, "d", sleep=no_sleep, now=now + traces.OUTBOX_MAX_AGE + 3600)
    assert traces._batch_files(directory) == []


def test_offline_keeps_everything_and_counts_no_attempt(home, monkeypatch):
    endpoint = "http://127.0.0.1:9" + OTLP + "/v1/traces"
    path = traces.stash(traces.outbox_dir(endpoint, "k"), b"{}")
    for _ in range(traces.MAX_ATTEMPTS + 1):
        traces.drain(endpoint, "k", "d", sleep=no_sleep)
    assert path.exists() and traces.load_meta(traces.outbox_dir(endpoint, "k")) == {}


def test_outbox_is_bounded_in_bytes(home, monkeypatch):
    directory = traces.outbox_dir("https://a.example/x", "k")
    paths = [traces.stash(directory, b"x" * 1000) for _ in range(5)]
    monkeypatch.setattr(traces, "OUTBOX_MAX_BYTES", 2500)
    traces.prune(directory)
    assert [p.exists() for p in paths] == [False, False, False, True, True]  # oldest go first


def test_send_timeout_grows_with_the_body():
    assert traces.post_timeout(b"") == traces.POST_TIMEOUT
    assert traces.post_timeout(b"x" * 4 * 1024 * 1024) == traces.POST_TIMEOUT + 32


def test_outbox_order_survives_a_clock_step_back(home, monkeypatch):
    directory = traces.outbox_dir("https://a.example/x", "k")
    first = traces.stash(directory, b'{"1":1}')
    monkeypatch.setattr(traces.time, "time_ns", lambda: 1)
    second = traces.stash(directory, b'{"2":1}')
    assert traces._batch_files(directory) == [first, second]


# --------------------------------------------------------------------------- lows


def test_a_busy_session_end_is_replayed_later(home, server, tmp_path, monkeypatch):
    """The SessionEnd firing could not get the lock: the held async turn still ships later."""
    from test_langfuse_parity import MANIFEST
    write_settings(home, server.url)
    spec = MANIFEST["async_agent_deferred"]
    shutil.copytree((PARITY / spec["transcript"]).parent, tmp_path / "agent")
    transcript = tmp_path / "agent" / Path(spec["transcript"]).name
    session = spec["session_id"]
    traces.run(payload(transcript, "Stop", session), sleep=no_sleep)
    assert server.requests == []  # held until the session ends
    monkeypatch.setattr(traces, "SESSION_END_LOCK_TIMEOUT", 0.2)
    lock = traces.traces_dir() / "locks" / f"session-{traces._session_tag(session)}.lock"
    with traces.file_lock(lock, 1):
        traces.safe_run(payload(transcript, "SessionEnd", session))
    assert server.requests == [] and list(traces.deferred_dir().glob("*.json"))
    other = tmp_path / "other.jsonl"
    other.touch()
    traces.run(payload(other, "Stop", "another-session"), sleep=no_sleep)  # any later firing
    names = {s["name"] for r in server.requests for s in json.loads(r["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"]}
    assert "Subagent: Long research" in names and not list(traces.deferred_dir().glob("*.json"))


def test_span_ids_do_not_depend_on_the_transcript_path(tmp_path):
    a = run_scenario("tool_turn", tmp_path / "a")
    from test_langfuse_parity import MANIFEST
    spec = MANIFEST["tool_turn"]
    shutil.copytree((PARITY / spec["transcript"]).parent, tmp_path / "b")
    moved = tmp_path / "b" / "renamed-elsewhere.jsonl"
    (tmp_path / "b" / Path(spec["transcript"]).name).rename(moved)
    hook = traces.load_hook({}, tmp_path / "b-state")
    b = traces.collect_spans(hook, spec["session_id"], moved, True)
    assert sorted(s["spanId"] for f in a for s in f) == sorted(s["spanId"] for s in b)


def test_span_ids_include_the_emission_key_across_firings():
    """Two observations that look alike, emitted by different firings, get different ids; the
    same observation gets the same id in any firing."""
    def span_id(key):
        tracer = traces.otlp._Tracer()
        span = traces.otlp.RecordedSpan(tracer, "Tool: X", 5, trace_id=1, span_id=0, parent=None)
        traces.otlp.set_emission_key(key)
        tracer.assign_id(span, "tool", {"tool_id": None})
        return span.span_id

    assert span_id("tool:a") != span_id("tool:b")
    assert span_id("tool:a") == span_id("tool:a")
    assert traces.otlp.take_emission_key() is None  # consumed by the span that took it


@posix_only
def test_private_permissions(home, server, tmp_path):
    write_settings(home, server.url)
    server.script = [(503, {})] * 3
    traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep)
    base = traces.traces_dir()
    for path in (base, base / "state", base / "outbox", base / "locks"):
        assert path.stat().st_mode & 0o777 == 0o700, path
    files = [base / "forgebench_traces.log", base / "state" / "langfuse_state.json", base / "consent.json",
             *traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))]
    for path in files:
        assert path.stat().st_mode & 0o777 == 0o600, path
    assert os.umask(0o022) == 0o022 and os.umask(0o022) == 0o022  # restored after the run


def test_old_lock_files_are_swept(home):
    locks = traces.traces_dir() / "locks"
    old, fresh = locks / "session-aaaa.lock", locks / "session-bbbb.lock"
    with traces.file_lock(old, 1), traces.file_lock(fresh, 1):
        pass
    os.utime(old, (0, 0))
    traces.sweep_locks()
    assert not old.exists() and fresh.exists()


def test_logs_hold_counts_and_status_only(home, server, tmp_path):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    hook = traces.load_hook()
    hook.info(f"emit_turn failed: KeyError: '{transcript}' in session-simple")
    log = (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert "parser: emit_turn failed" in log
    for secret in ("session-simple", str(tmp_path), "LLM Call", "Conversational Turn", "Say hello", "sk_good"):
        assert secret not in log
    assert not list(traces.traces_dir().rglob("langfuse_hook.log"))  # the vendored log is never written


def test_left_out_span_is_logged_by_type_not_name(home, monkeypatch):
    monkeypatch.setattr(traces, "MAX_BATCH_BYTES", 5000)
    span = _span("tool", "x" * 6000)
    span["name"] = "Subagent: secret task description"
    traces.batches([span], traces.resource_attributes("d", "s"))
    log = (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert "a tool span left out" in log and "secret task" not in log


def test_windows_serialises_the_shared_parser_state(home, monkeypatch):
    calls = []

    class FakeMsvcrt:
        LK_NBLCK, LK_UNLCK = 2, 0

        @staticmethod
        def locking(fd, mode, n):
            calls.append(mode)

    monkeypatch.setattr(traces, "is_windows", lambda: True)
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    with traces.state_lock():
        assert (traces.traces_dir() / "locks" / "state.lock").exists()
    assert calls == [2, 0]
    monkeypatch.setattr(traces, "is_windows", lambda: False)
    assert isinstance(traces.state_lock(), contextlib.nullcontext)


def test_windows_pending_payloads_are_bounded_and_cleaned(home, monkeypatch):
    pending = traces.private_dir(traces.traces_dir() / "pending")
    stale = pending / "payload-old.json"
    stale.write_text("{}")
    os.utime(stale, (0, 0))

    def no_python(*_, **__):
        raise OSError("cannot start")

    monkeypatch.setattr(traces.subprocess, "Popen", no_python)
    with pytest.raises(OSError):
        traces.spawn_windows(b'{"session_id": "s"}')
    assert list(pending.iterdir()) == []  # the stale one pruned, the new one removed again


def test_trim_history_truncates_a_single_message_over_the_cap():
    big = "é" * 20_000 + "😀" * 5_000 + "end"  # \u00e9 and surrogate pairs: escapes as sent
    for messages in ([{"role": "user", "content": big}],
                     _history(3, 10) + [{"role": "user", "content": [{"type": "text", "text": big}]}]):
        text = json.dumps(messages)
        trimmed, dropped = traces.trim_history(text)
        assert len(trimmed) <= traces.MAX_FIELD_CHARS
        kept = json.loads(trimmed)  # valid JSON
        assert dropped == len(messages) - 1
        content = kept[-1]["content"]
        value = content if isinstance(content, str) else content[0]["text"]
        cut = int(value.rsplit("truncated ", 1)[1].split(" ")[0])
        assert value.endswith(f" [... truncated {cut} characters]")
        assert big.startswith(value[: -len(f" [... truncated {cut} characters]")])  # a prefix, whole characters
        assert len(big) - cut == len(value) - len(f" [... truncated {cut} characters]")
        assert traces.trim_history(text) == (trimmed, dropped)  # deterministic


# --------------------------------------------------------------------------- settings re-read every firing (open question, N2)


def test_options_are_re_read_from_the_saved_settings_every_firing(home, server, monkeypatch):
    write_settings(home, server.url)
    assert traces.telemetry_on()
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    assert not traces.telemetry_on()  # saved off in /config mid-session: off at the next firing
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TELEMETRY")
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES")
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {
        "telemetry": True, "transcript_traces": True}}})  # Booleans, as /config saves them
    assert traces.telemetry_on()


# --------------------------------------------------------------------------- re-review round 3: who may delete


def _stashed_and_watermark(home, server, tmp_path) -> tuple[Path, float]:
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    server.script = [(503, {})] * 3
    traces.run(payload(transcript), sleep=no_sleep)  # a batch stays stashed
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    return transcript, json.loads(traces.consent_path().read_text())["not_before"]


def test_an_off_only_in_a_stale_session_env_deletes_nothing(home, server, tmp_path, monkeypatch):
    """Saved on in /config while an older session (started with the option off) is still open:
    that session sends nothing, but its Stops never delete the outbox or move the watermark."""
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": True}}})
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "false")  # the old session's env
    assert traces.gate() == (None, traces.SESSION)
    assert traces.hook_main() == 0
    traces.run(payload(transcript, session="session-old"), sleep=no_sleep)
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert json.loads(traces.consent_path().read_text())["not_before"] == before
    assert len(server.requests) == 3  # the old session sent nothing


@pytest.mark.parametrize("content", ["", "{not json", "[1]"])
def test_unreadable_settings_skip_the_firing_and_delete_nothing(home, server, tmp_path, content):
    """Opus E1: settings truncated or mid-write at a Stop: nothing sent, nothing deleted, the
    watermark not moved; the turn is sent once the settings are back."""
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    path = home / "claude" / "settings.json"
    good = path.read_text()
    append_turn(transcript, 2, time.time() - 1)
    path.write_text(content)
    assert traces.gate() == (None, traces.UNKNOWN)
    assert traces.hook_main() == 0
    traces.run(payload(transcript), sleep=no_sleep)
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert json.loads(traces.consent_path().read_text())["not_before"] == before
    assert len(server.requests) == 3
    path.write_text(good)
    traces.run(payload(transcript), sleep=no_sleep)
    assert "Prompt 2." in sent_prompts(server)


def test_another_editions_exporter_is_left_alone(home, server, tmp_path, monkeypatch):
    """Opus E5: the dev edition's hook (its own URL, option default off) fires beside the prod
    edition that owns the exporter: it neither sends nor deletes nor moves any watermark."""
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "https://api.dev.forgebench.ai")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES", "false")
    assert traces.gate() == (None, traces.FOREIGN)
    traces.run(payload(transcript), sleep=no_sleep)
    consent = json.loads(traces.consent_path().read_text())
    assert consent["not_before"] == before and not consent.get("sessions")
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert len(server.requests) == 3


def test_another_claude_config_dir_never_touches_this_ones_data(home, server, tmp_path, monkeypatch):
    """Opus E4: a Stop in a second Claude configuration (CLAUDE_CONFIG_DIR) with Full-transcript
    traces off deletes nothing of the first one's and moves none of its watermarks."""
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    append_turn(transcript, 2, time.time() - 1)  # finished in profile 1, its worker not yet run
    other = home / "claude2"
    other.mkdir()
    (other / "settings.json").write_text(json.dumps(
        {"pluginConfigs": {"forgebench@forgebench": {"options": {"transcript_traces": False}}}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    traces.hook_main()
    traces.run(payload(transcript), sleep=no_sleep)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert json.loads(traces.consent_path().read_text())["not_before"] == before
    traces.run(payload(transcript), sleep=no_sleep)
    assert "Prompt 2." in sent_prompts(server)


def test_another_endpoints_batches_are_kept_not_sent(home, server):
    elsewhere = "https://other.example/v1/telemetry/otlp/v1/traces"
    kept = traces.stash(traces.outbox_dir(elsewhere, "k"), b'{"elsewhere":1}')
    traces.stash(traces.outbox_dir(server.endpoint, "k"), b'{"here":1}')
    assert traces.drain(server.endpoint, "k", "d", sleep=no_sleep) == 1
    assert [r["body"] for r in server.requests] == [b'{"here":1}'] and kept.exists()
    os.utime(kept, (0, 0))  # past the age bound: then it goes
    traces.drain(server.endpoint, "k", "d", sleep=no_sleep)
    assert not kept.exists()


# --------------------------------------------------------------------------- re-review round 3: history (Opus H1)


def _all_bodies(server) -> str:
    return "\n".join(r["body"].decode() for r in server.requests)


def _saved_transcript_option(home, on: bool) -> None:
    path = home / "claude" / "settings.json"
    settings = json.loads(path.read_text())
    settings["pluginConfigs"] = {"forgebench@forgebench": {"options": {"transcript_traces": on}}}
    path.write_text(json.dumps(settings))


def test_content_from_while_off_never_rides_in_a_later_generation_input(home, server, tmp_path):
    """Opus E3: on (turn 1 sent), saved off, turn 2 "SECRET-WHILE-OFF" (Stop while closed), on
    again, turn 3: turn 3's generation input holds only turns that started after the watermark
    (turn 3 itself); the messages left out (turns 1 and 2) are counted in history_trimmed."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 5)
    transcript.write_text(transcript.read_text().replace("Prompt 2.", "SECRET-WHILE-OFF prompt"))
    traces.run(payload(transcript), sleep=no_sleep)
    time.sleep(0.02)
    _saved_transcript_option(home, True)
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]
    assert "SECRET-WHILE-OFF" not in _all_bodies(server)
    spans = json.loads(server.requests[-1]["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"]
    generation = next(s for s in spans if s["name"] == "LLM Call")
    attrs = {a["key"]: a["value"] for a in generation["attributes"]}
    history = json.loads(attrs["langfuse.observation.input"]["stringValue"])
    assert history == [{"role": "user", "content": "Prompt 3."}]
    assert attrs[traces.TRIMMED_ATTR] == {"intValue": "4"}  # turn 1: prompt + reply; turn 2: the same


def test_backlog_content_never_rides_in_the_first_consented_turn(home, server, tmp_path):
    write_settings(home, server.url, consent=False)
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 600)
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]
    assert "Say hello." not in _all_bodies(server) and "Prompt 2." not in _all_bodies(server)


def test_without_a_watermark_the_history_is_upstreams(tmp_path):
    """Parity: no watermark, no cut and no marker."""
    spans = [s for f in run_scenario("tool_turn", tmp_path) for s in f]
    assert not [a for s in spans for a in s["attributes"] if a["key"] == traces.TRIMMED_ATTR]


# --------------------------------------------------------------------------- re-review round 3: watermark


def test_a_turn_interrupted_while_off_is_not_sent_after_config_on(home, server, tmp_path):
    """Opus E2: saved off, turn 2 (its Stop finds the gate closed), turn 3 starts while off and is
    interrupted (no Stop), saved on in /config, turn 4: turn 3 is never sent."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 5)
    traces.run(payload(transcript), sleep=no_sleep)
    time.sleep(0.02)
    append_turn(transcript, 3, time.time())  # interrupted with Esc: no Stop
    time.sleep(0.02)
    _saved_transcript_option(home, True)  # /config on: no command runs
    append_turn(transcript, 4, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 4."]


def test_a_turn_started_while_off_is_not_sent_when_config_on_comes_before_its_stop(home, server, tmp_path):
    """Sonnet L2: saved off, turn 2 starts (UserPromptSubmit sees off), saved on before its Stop:
    turn 2 is not sent; the next turn is."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 1)
    assert traces.otel.main(["announce"]) == 0  # UserPromptSubmit of turn 2
    time.sleep(0.02)
    _saved_transcript_option(home, True)
    traces.run(payload(transcript), sleep=no_sleep)  # turn 2's Stop, gate open again
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]


def test_announce_records_nothing_on_a_machine_that_never_ran_the_hook(home, server):
    write_settings(home, server.url, consent=False,
                   pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    assert traces.otel.main(["announce"]) == 0
    assert not traces.traces_dir().exists()


@pytest.mark.parametrize("record", ['{"not_before": "nan"}', '{"not_before": NaN}', '{"not_before": Infinity}',
                                    '{"not_before": "garbage"}', '{"not_before": true}', "[1, 2]", "{broken"])
def test_a_watermark_that_is_not_a_number_fails_closed_and_heals(home, server, tmp_path, record):
    """Opus E7/E8: never "send everything"; the record is repaired to now, so later turns go."""
    write_settings(home, server.url, consent=False)
    traces.private_dir(traces.traces_dir())
    traces.consent_path().write_text(record)
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 30)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == []
    assert traces._finite(json.loads(traces.consent_path().read_text())["not_before"]) is not None
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]


def test_a_watermark_far_in_the_future_is_reset(home, server, tmp_path):
    """Opus E11: a closed firing while the clock was 5 h ahead must not hold every turn back."""
    write_settings(home, server.url)
    traces.bump_watermark(None, now=time.time() + 5 * 3600)
    traces.bump_watermark("session-simple", now=time.time() + 5 * 3600)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)  # the fixture's old turn: still before now
    append_turn(transcript, 2, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 2."]


def test_first_firing_without_a_record_sends_a_turn_that_started_after_the_settings_were_saved(home, server, tmp_path):
    """Sonnet L4: no consent.json (consent given in a way this machine did not see): the turn in
    progress, which started after the settings were saved on, is sent; earlier ones are not."""
    write_settings(home, server.url, consent=False)
    saved = (home / "claude" / "settings.json").stat().st_mtime
    os.utime(home / "claude" / "settings.json", (saved - 60, saved - 60))
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, saved - 120)  # before the settings were saved
    append_turn(transcript, 3, saved - 30)  # after: the turn whose Stop this is
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]


def test_a_skipped_turn_without_a_timestamp_is_never_sent(home, server, tmp_path):
    """Nit: a turn whose prompt row has no timestamp cannot be shown to be after consent."""
    write_settings(home, server.url, consent=False)
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() + 1)
    rows = [json.loads(line) for line in transcript.read_text().splitlines()]
    rows[-2]["timestamp"] = ""
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows))
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == []


def test_a_key_change_while_on_sends_nothing_of_the_old_account_under_the_new_key(home, server, tmp_path):
    """Opus L3: enable again as another account while hook mode stays on: a turn that finished
    under account A is not sent with B's key; B's own later turns are."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    append_turn(transcript, 2, time.time() - 1)  # account A's turn; its Stop comes after the switch
    path = home / "claude" / "settings.json"
    path.write_text(path.read_text().replace("sk_good", "sk_other"))
    marker = traces.traces_dir() / "state" / "account-a-rows.json"  # stands for A's held rows
    marker.write_text("{}")
    traces.run(payload(transcript), sleep=no_sleep)
    assert not marker.exists()  # the parser state of account A is gone
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]
    assert server.requests[-1]["headers"]["authorization"] == "Bearer sk_other"
    assert "Prompt 2." not in _all_bodies(server)


# --------------------------------------------------------------------------- re-review round 3: folders


def test_an_unusable_state_folder_never_falls_back_to_the_langfuse_plugins(home, server, tmp_path, monkeypatch):
    """Opus L4: upstream falls back to ~/.claude/state when its folder is not writable; the hook
    skips the firing instead and writes nothing there."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    real_access = os.access
    state = str(traces.traces_dir() / "state")
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: False if str(path) == state else real_access(path, mode, **kw))
    traces.run(payload(transcript), sleep=no_sleep)
    assert server.requests == [] and not (home / ".claude" / "state").exists()
    assert "state folder is not writable" in (traces.traces_dir() / "forgebench_traces.log").read_text()


@posix_only
def test_missing_parents_are_created_private_whatever_the_umask(home):
    """Sonnet N2: `otel` commands (no private umask) can create the state folder first."""
    old = os.umask(0o022)
    try:
        traces.bump_watermark()
    finally:
        os.umask(old)
    for path in (traces.otel.state_dir(), traces.traces_dir().parent, traces.traces_dir(), traces.traces_dir() / "locks"):
        assert path.stat().st_mode & 0o777 == 0o700, path


# --------------------------------------------------------------------------- review round 4: compaction (Opus H1)


def _compaction(when: float, text: str, trigger: str = "auto", flagged: bool = True, reply: bool = True,
                n: str = "c", parent: str | None = None) -> list[dict]:
    """What Claude Code writes when it compacts: a ``compact_boundary`` row (``logicalParentUuid``:
    the last row it summarises, ``parent``), the summary as a user row linked to it
    (``parentUuid``, ``isCompactSummary``), and (auto-compaction mid-turn, or a resumed model) a
    reply."""
    summary = {"type": "user", "timestamp": iso(when + 0.5), "sessionId": "session-simple", "uuid": f"summary-{n}",
               "parentUuid": f"boundary-{n}",
               "message": {"role": "user", "content": "Summary of the conversation so far: " + text}}
    if flagged:
        summary.update({"isCompactSummary": True, "isVisibleInTranscriptOnly": True})
        summary["message"]["content"] = f"{traces.COMPACT_TEXT} that ran out of context. " + text
    rows = [{"type": "system", "subtype": "compact_boundary", "timestamp": iso(when), "sessionId": "session-simple",
             "uuid": f"boundary-{n}", "parentUuid": None, "logicalParentUuid": parent,
             "content": "Conversation compacted", "compactMetadata": {"trigger": trigger}},
            summary]
    if reply:
        rows.append({"type": "assistant", "timestamp": iso(when + 1), "sessionId": "session-simple",
                     "uuid": f"after-{n}", "requestId": f"req-{n}",
                     "message": {"id": f"msg-{n}", "role": "assistant", "model": "claude-test",
                                 "content": [{"type": "text", "text": "Continuing."}],
                                 "usage": {"input_tokens": 1, "output_tokens": 1}}})
    return rows


def _append_rows(transcript: Path, rows: list[dict]) -> None:
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(r) + "\n" for r in rows))


def _on_off_on_with_secret(home, server, tmp_path) -> Path:
    """Turn 1 sent, saved off, turn 2 "SECRET-WHILE-OFF" (Stop while closed), saved on again."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 5)
    transcript.write_text(transcript.read_text().replace("Prompt 2.", "SECRET-WHILE-OFF prompt"))
    traces.run(payload(transcript), sleep=no_sleep)
    time.sleep(0.02)
    _saved_transcript_option(home, True)
    time.sleep(0.02)
    return transcript


@pytest.mark.parametrize("trigger, flagged", [("auto", True), ("manual", True), ("auto", False)])
def test_a_compaction_summary_of_content_from_while_off_is_never_sent(home, server, tmp_path, trigger, flagged):
    """Opus H1 (N1c): after the re-enable, turn 3 is compacted mid-turn (auto), or /compact
    runs and the model replies (manual), or an older build writes the summary without its flag:
    the summary covers turn 2, from while off. It is not sent as a turn, and not in turn 4's
    history; turns 3 and 4 are."""
    transcript = _on_off_on_with_secret(home, server, tmp_path)
    now = time.time()
    append_turn(transcript, 3, now)
    _append_rows(transcript, _compaction(now + 2, "the user shared SECRET-WHILE-OFF earlier", trigger, flagged,
                                         parent="assistant-new-3"))
    traces.run(payload(transcript), sleep=no_sleep)
    append_turn(transcript, 4, now + 5)
    traces.run(payload(transcript), sleep=no_sleep)
    # the summary is left out; the reply written after it (the rest of turn 3) is sent
    assert sent_prompts(server) == ["Say hello.", "Prompt 3.", traces.COMPACT_PLACEHOLDER, "Prompt 4."]
    assert "SECRET-WHILE-OFF" not in _all_bodies(server) and "Continuing." in _all_bodies(server)


def test_a_compaction_summary_of_a_resumed_pre_opt_in_session_is_never_sent(home, server, tmp_path):
    """Opus H1 (N1b): a session from before opt-in, resumed in hook mode; auto-compaction later
    summarises the whole pre-consent conversation and the model goes on."""
    write_settings(home, server.url, consent=False)
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 600)
    transcript.write_text(transcript.read_text().replace("Prompt 2.", "PRE-CONSENT-SECRET"))
    traces.bump_watermark()  # session start: switched to the hook
    time.sleep(0.02)
    now = time.time()
    append_turn(transcript, 3, now)
    _append_rows(transcript, _compaction(now + 2, "earlier the user pasted PRE-CONSENT-SECRET", parent="assistant-new-3"))
    append_turn(transcript, 4, now + 5)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3.", traces.COMPACT_PLACEHOLDER, "Prompt 4."]
    assert "PRE-CONSENT-SECRET" not in _all_bodies(server)


def test_a_compaction_summary_of_a_session_all_after_consent_is_sent(home, server, tmp_path):
    """Not over-blocked: in a session that started after consent, the summary is upstream's turn."""
    write_settings(home, server.url, consent=False)
    traces.bump_watermark(now=time.time() - 3600)
    transcript = tmp_path / "t.jsonl"
    now = time.time()
    append_turn(transcript, 1, now - 60)
    _append_rows(transcript, _compaction(now - 30, "the user said hello", parent="assistant-new-1"))
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server)[0] == "Prompt 1."
    assert any(p.startswith(traces.COMPACT_TEXT) for p in sent_prompts(server))


# --------------------------------------------------------------------------- review round 4: subagent marker (Sonnet L2)


def test_history_trimmed_is_only_on_the_turns_own_generations(tmp_path):
    """The consent cut applies to the turn's session history; a subagent's generations carry its
    own transcript's history (its turns from before consent are left out whole, not counted), so
    they get no marker."""
    source = PARITY / "fixtures" / "upstream" / "nested_subagents"
    shutil.copytree(source, tmp_path / "w")
    transcript = tmp_path / "w" / "transcript.jsonl"
    rows = transcript.read_text().splitlines()
    earlier = [
        {"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "sessionId": "session-nested", "uuid": "u-early",
         "message": {"role": "user", "content": "Earlier prompt."}},
        {"type": "assistant", "timestamp": "2026-01-01T00:00:01.000Z", "sessionId": "session-nested",
         "uuid": "a-early", "requestId": "req-early",
         "message": {"id": "msg-early", "role": "assistant", "model": "claude-test",
                     "content": [{"type": "text", "text": "Earlier reply."}], "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]
    transcript.write_text("\n".join(rows[:3] + [json.dumps(r) for r in earlier] + rows[3:]) + "\n")
    hook = traces.load_hook({}, tmp_path / "state")
    cutoff = time.mktime(time.strptime("2026-01-01T00:04:00", "%Y-%m-%dT%H:%M:%S")) - time.timezone
    spans = []
    for event in ("Stop", "SessionEnd"):
        spans += traces.collect_spans(hook, "session-nested", transcript, event == "SessionEnd", cutoff)
    marked = {s["name"]: {a["key"]: a["value"] for a in s["attributes"]}.get(traces.TRIMMED_ATTR) for s in spans
              if s["name"].endswith("LLM Call")}
    assert marked["LLM Call"] == {"intValue": "2"}
    assert [s for s in spans if s["name"] == "Subagent LLM Call"]
    assert all(traces.TRIMMED_ATTR not in {a["key"] for a in s["attributes"]}
               for s in spans if s["name"] == "Subagent LLM Call")


# --------------------------------------------------------------------------- review round 4: gate scopes (Opus M1, Sonnet M1)


@posix_only
def test_a_stale_off_session_moves_its_own_watermark_through_the_hook(home, server, tmp_path):
    """Opus M1 (N3): the session started while off (Claude Code exports its traces itself); the
    option is then saved on. Its Stops (through the real hook entry) move its watermark, so when
    it is resumed with the hook on, the turns Claude Code already exported are not sent again."""
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": True}}})
    transcript = simple_transcript(tmp_path)
    append_turn(transcript, 2, time.time() - 1)
    proc = subprocess.run([sys.executable, str(SHIM), str(SCRIPT), "hook"], input=json.dumps(payload(transcript)).encode(),
                          env=_hook_env(home, "true", "false"), capture_output=True, timeout=20)
    assert proc.returncode == 0 and proc.stdout == b"" and proc.stderr == b""
    assert traces._session_tag("session-simple") in json.loads(traces.consent_path().read_text()).get("sessions", {})
    traces.run(payload(transcript), sleep=no_sleep)  # resumed in a session started with the hook on
    assert server.requests == []
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 3."]


def test_a_non_owning_edition_saved_off_never_touches_the_owners_data(home, server, tmp_path, monkeypatch):
    """Sonnet M1: prod owns the exporter and has Full-transcript traces saved on; the dev edition
    (installed beside it) has them saved off. Dev's hook neither deletes prod's outbox nor moves
    any watermark, in the cheap path and in the worker."""
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    write_settings(home, server.url, pluginConfigs={
        "forgebench@forgebench": {"options": {"transcript_traces": True}},
        "forgebench@forgebench-dev": {"options": {"transcript_traces": False}}})
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "https://api.dev.forgebench.ai")
    assert traces.cheap_state() == traces.FOREIGN
    assert traces.gate() == (None, traces.FOREIGN)
    assert traces.hook_main() == 0
    traces.run(payload(transcript), sleep=no_sleep)
    assert traces.otel.main(["announce"]) == 0
    consent = json.loads(traces.consent_path().read_text())
    assert consent["not_before"] == before and not consent.get("sessions") and not consent.get("closed")
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert (traces.traces_dir() / "state").exists()


# --------------------------------------------------------------------------- review round 4: consent times (Opus L1/L2/L3)


def test_an_unrelated_settings_write_after_the_on_save_does_not_lose_the_next_turn(home, server, tmp_path):
    """Opus L1 (N4): saved off (closed firing), saved on in /config, turn 3 starts (its
    UserPromptSubmit records when traces were saved on), then /model writes the settings before
    turn 3's Stop: turn 3 is still sent."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 5)
    traces.run(payload(transcript), sleep=no_sleep)  # closed
    time.sleep(0.05)
    _saved_transcript_option(home, True)  # /config on
    time.sleep(0.05)
    append_turn(transcript, 3, time.time())
    assert traces.otel.main(["announce"]) == 0  # turn 3's UserPromptSubmit
    time.sleep(0.05)
    path = home / "claude" / "settings.json"
    settings = json.loads(path.read_text())
    settings["model"] = "opus"  # /model before turn 3's Stop
    path.write_text(json.dumps(settings))
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]


@pytest.mark.parametrize("prompt_seen", [True, False])
def test_settings_restored_with_an_old_mtime_never_release_a_turn_started_while_off(home, server, tmp_path,
                                                                                    prompt_seen):
    """Opus L2 (N4b): turn 3 starts while off and is interrupted; the settings are then restored
    (on) with their old mtime (cp -p, rsync -a): turn 3 is not sent; turn 4 is. Also when turn
    3's prompt hook did not record it (the mtime, older than the closed check, is not used)."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    path = home / "claude" / "settings.json"
    on_text, old = path.read_text(), path.stat().st_mtime
    _saved_transcript_option(home, False)
    append_turn(transcript, 2, time.time() - 5)
    traces.run(payload(transcript), sleep=no_sleep)  # closed
    time.sleep(0.02)
    append_turn(transcript, 3, time.time())  # started while off, interrupted (no Stop)
    if prompt_seen:
        traces.note_turn_start()
    time.sleep(0.02)
    path.write_text(on_text)
    os.utime(path, (old, old))
    append_turn(transcript, 4, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 4."]


def test_announce_never_waits_long_for_a_busy_consent_lock(home, server):
    """Opus L3 (N5b): the prompt hook only tries the consent lock briefly; busy, it skips."""
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    with traces.file_lock(traces.traces_dir() / "locks" / "consent.lock", 1):
        start = time.monotonic()
        assert traces.otel.main(["announce"]) == 0
        assert time.monotonic() - start < 2.0
    assert not json.loads(traces.consent_path().read_text()).get("closed")  # not under the lock...
    assert list(traces.marks_dir().glob("*.json"))  # ...but beside it, merged by the next holder


# --------------------------------------------------------------------------- review round 4: folders (Opus L4/L5, Sonnet L3)


def test_folders_of_configurations_that_are_gone_are_aged_out(home, server, tmp_path):
    write_settings(home, server.url)
    root = traces.traces_root()
    old = time.time() - traces.PROFILE_MAX_AGE - 60

    def profile(tag: str, settings: Path | None, when: float) -> Path:
        folder = root / tag
        (folder / "outbox").mkdir(parents=True)
        (folder / "outbox" / "1-a.json").write_text("{}")
        if settings is not None:
            (folder / traces.PROFILE_FILE).write_text(json.dumps({"settings": str(settings)}))
        (folder / "consent.json").write_text(json.dumps({"not_before": 123, "closed": True, "closed_at": 456}))
        (folder / "locks").mkdir()
        for path in [*folder.rglob("*"), folder]:
            os.utime(path, (when, when))
        return folder

    gone = profile("a" * 16, tmp_path / "deleted" / "settings.json", old)
    unknown = profile("b" * 16, None, old)
    alive = profile("c" * 16, home / "claude" / "settings.json", old)
    recent = profile("d" * 16, tmp_path / "deleted" / "settings.json", time.time())
    traces.run(payload(simple_transcript(tmp_path)), sleep=no_sleep)
    # Opus L4 (R8): the consent record of a configuration whose settings are gone (perhaps a
    # volume not mounted right now) stays; Sonnet L3: a folder whose settings path is unknown stays
    assert gone.exists() and sorted(p.name for p in gone.iterdir()) == ["consent.json", traces.PROFILE_FILE]
    assert json.loads((gone / "consent.json").read_text()) == {"not_before": 123, "closed": True, "closed_at": 456}
    assert (unknown / "outbox" / "1-a.json").exists()
    assert (alive / "outbox" / "1-a.json").exists() and (recent / "outbox" / "1-a.json").exists()
    record = json.loads((traces.traces_dir() / traces.PROFILE_FILE).read_text())
    assert record == {"settings": traces.settings_key()}


@posix_only
def test_a_configuration_reached_through_a_symlink_is_one_profile(home, tmp_path):
    real = tmp_path / "real-claude"
    real.mkdir()
    link = tmp_path / "link-claude"
    link.symlink_to(real)
    assert traces.profile_tag(real / "settings.json") == traces.profile_tag(link / "settings.json")
    assert traces.profile_tag(real / "settings.json") == traces.profile_tag(real / "." / "settings.json")


# --------------------------------------------------------------------------- review round 5: editions (Sonnet M1)


@pytest.mark.parametrize("owner", ["forgebench", "forgebench-dev"])
def test_the_owning_edition_reads_only_its_own_saved_options(home, server, tmp_path, monkeypatch, owner):
    """Sonnet M1 (round 4): the owning edition has Full-transcript traces saved on; the other
    edition has a distinct control URL and has them saved off. The owner's hook neither
    deletes its outbox nor moves its watermark, and still sends; its own saved off still closes."""
    other = "forgebench-dev" if owner == "forgebench" else "forgebench"
    monkeypatch.setattr(traces.launcher, "manifest_default",
                        lambda key, real=traces.launcher.manifest_default: owner if key == "marketplace" else real(key))
    assert traces.otel.own_plugin_entry() == f"forgebench@{owner}"
    transcript, before = _stashed_and_watermark(home, server, tmp_path)
    server.requests.clear()
    write_settings(home, server.url, pluginConfigs={
        f"forgebench@{owner}": {"options": {"forgebench_url": server.url,
                                             "transcript_traces": True, "telemetry": True}},
        f"forgebench@{other}": {"options": {"forgebench_url": "https://other.example.test",
                                             "transcript_traces": False, "telemetry": False}}})
    monkeypatch.setattr(traces.launcher, "can_detach", lambda: False)  # hook_main: the cheap path only
    assert traces.cheap_state() == traces.ON
    assert traces.hook_main() == 0
    assert traces.otel.main(["announce"]) == 0
    consent = json.loads(traces.consent_path().read_text())
    assert consent["not_before"] == before and not consent.get("closed")
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert traces.gate()[1] == traces.OPEN
    traces.run(payload(transcript), sleep=no_sleep)  # the worker: nothing deleted either
    assert traces._batch_files(traces.outbox_dir(server.endpoint, "sk_good"))
    assert (traces.traces_dir() / "state").exists()
    write_settings(home, server.url, pluginConfigs={
        f"forgebench@{owner}": {"options": {"forgebench_url": server.url, "transcript_traces": False}},
        f"forgebench@{other}": {"options": {"forgebench_url": "https://other.example.test",
                                             "transcript_traces": True}}})
    assert traces.cheap_state() == traces.SAVED_OFF and traces.gate()[1] == traces.MACHINE


# --------------------------------------------------------------------------- review round 5: locks and clock (Opus L1/L2/L3)


def _consent_lock():
    return traces.file_lock(traces.traces_dir() / "locks" / "consent.lock", 1)


def test_a_prompt_typed_while_off_is_recorded_even_when_the_consent_lock_is_busy(home, server, tmp_path):
    """Opus L1 (R5): saved off, a prompt typed while the consent lock is held: the closed moment
    is written beside the lock and merged later, so the turn is not sent when traces are saved
    on again before its Stop."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)  # open firing: nothing closed
    _saved_transcript_option(home, False)  # /config off (no hook ran)
    start = time.time()
    with _consent_lock():
        traces.note_turn_start()  # the prompt typed while off: lock busy
    append_turn(transcript, 2, start)
    transcript.write_text(transcript.read_text().replace("Prompt 2.", "SECRET-WHILE-OFF"))
    time.sleep(0.02)
    _saved_transcript_option(home, True)  # /config on before the Stop
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello."]
    assert "SECRET-WHILE-OFF" not in _all_bodies(server)
    assert not list(traces.marks_dir().glob("*.json"))  # merged and removed
    append_turn(transcript, 3, time.time() + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]


@posix_only
@pytest.mark.parametrize("which", ["saved-off", "stale-off"])
def test_the_stop_hook_never_waits_long_for_a_busy_consent_lock(home, server, tmp_path, which):
    """Opus L2 (R13): with the consent lock held, the Stop hook's cheap path (saved off: close
    and delete; stale off: this session's watermark) returns well within its 10 s timeout, and
    the moment it recorded is merged by the next holder of the lock."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    if which == "saved-off":
        _saved_transcript_option(home, False)
    env = _hook_env(home, "true", "false" if which == "stale-off" else "true")
    with _consent_lock():
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(SHIM), str(SCRIPT), "hook"], input=json.dumps(payload(transcript)).encode(),
                              env=env, capture_output=True, timeout=20)
        took = time.monotonic() - start
    assert proc.returncode == 0 and proc.stdout == b"" and proc.stderr == b""
    assert took < 3.0, took
    with traces.consent_record() as data:  # the next holder merges the side record
        pass
    if which == "saved-off":
        assert data.get("closed") is True and not (traces.traces_dir() / "state").exists()
    else:
        assert traces._session_tag("session-simple") in data.get("sessions", {})


def test_a_closed_moment_ahead_of_the_clock_counts_as_now(home, server, tmp_path):
    """Opus L3 (R6): a prompt typed while off with the clock 3 h ahead; the clock is corrected
    and traces saved on: consent dates from now (not now + 5 minutes), so the next turn is sent."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    _saved_transcript_option(home, False)
    traces.note_turn_start(now=time.time() + 3 * 3600)  # clock 3 h ahead
    _saved_transcript_option(home, True)
    traces.note_turn_start()  # the first open prompt
    assert json.loads(traces.consent_path().read_text())["not_before"] <= time.time()
    append_turn(transcript, 2, time.time() + 0.01)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 2."]


def test_a_watermark_slightly_ahead_of_the_clock_counts_as_now(home, server, tmp_path):
    """A watermark 2 minutes ahead (written while the clock ran ahead) counts as now: it holds
    back no turn that starts after it is first read."""
    write_settings(home, server.url)
    traces.bump_watermark(None, now=time.time() + 120)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)  # read: now
    assert json.loads(traces.consent_path().read_text())["not_before"] <= time.time()
    append_turn(transcript, 2, time.time() + 0.01)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 2."]


def test_a_side_record_never_lowers_a_later_closed_moment(home):
    """A busy moment merged after a later closed check keeps the later ``closed_at``: an
    earlier one would let an unrelated settings write between the two release turns."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    traces.otel.write_json(traces.consent_path(), {"not_before": now - 100, "closed": True, "closed_at": now - 10})
    traces.write_mark(now - 50, None, closed=True)
    with traces.consent_record() as data:
        pass
    assert data["closed_at"] == now - 10 and data["closed"] is True and data["not_before"] == now - 50
    assert not list(traces.marks_dir().glob("*.json"))


# --------------------------------------------------------------------------- review round 5: compaction (Opus M1, Sonnet L1/L2)


@pytest.mark.parametrize("with_boundary", [True, False])
def test_a_file_that_starts_at_a_compaction_never_sends_its_summary(home, server, tmp_path, with_boundary):
    """Opus M1 (R1): a resume or fork that copied only the chain after the last compaction: the
    file starts with the boundary (or, older builds, the flagged summary alone) and the summary
    (written after consent). What it summarises is not in the file: unknown, so the summary is
    left out; its reply and later turns are sent."""
    write_settings(home, server.url, consent=False)
    traces.bump_watermark()  # consent now
    time.sleep(0.02)
    now = time.time()
    transcript = tmp_path / "t.jsonl"
    rows = _compaction(now, "the user pasted PRE-CONSENT-SECRET", parent="not-in-this-file")
    _append_rows(transcript, rows if with_boundary else rows[1:])
    append_turn(transcript, 2, now + 3)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == [traces.COMPACT_PLACEHOLDER, "Prompt 2."]
    assert "PRE-CONSENT-SECRET" not in _all_bodies(server) and "Continuing." in _all_bodies(server)


def test_a_summary_whose_boundary_points_outside_the_file_is_never_sent(home, server, tmp_path):
    """Opus M1: rows before the summary are in the file, all after consent, but the boundary's
    ``logicalParentUuid`` (the last row it summarises) is not: the summary covers rows this file
    does not hold, so it is left out."""
    write_settings(home, server.url, consent=False)
    traces.bump_watermark(now=time.time() - 3600)
    transcript = tmp_path / "t.jsonl"
    now = time.time()
    append_turn(transcript, 1, now - 60)
    _append_rows(transcript, _compaction(now - 30, "the user pasted PRE-CONSENT-SECRET", parent="elsewhere"))
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Prompt 1.", traces.COMPACT_PLACEHOLDER]
    assert "PRE-CONSENT-SECRET" not in _all_bodies(server)


@pytest.mark.parametrize("flag", ["isCompactSummary", "isVisibleInTranscriptOnly"])
def test_a_summary_known_only_by_its_flag_is_never_sent(home, server, tmp_path, flag):
    """Sonnet L1: a summary row with its flag only (other wording, no boundary before it) that
    covers content from while traces were off: not sent, as a turn or in later history."""
    transcript = _on_off_on_with_secret(home, server, tmp_path)
    now = time.time()
    append_turn(transcript, 3, now)
    _append_rows(transcript, [{"type": "user", "timestamp": iso(now + 2), "sessionId": "session-simple",
                               "uuid": "flagged-summary", flag: True,
                               "message": {"role": "user", "content": "Condensed notes: SECRET-WHILE-OFF was shared"}},
                              _compaction(now + 2, "", n="r")[2]])  # the reply
    append_turn(transcript, 4, now + 5)
    traces.run(payload(transcript), sleep=no_sleep)
    assert "SECRET-WHILE-OFF" not in _all_bodies(server)
    assert sent_prompts(server)[0] == "Say hello." and sent_prompts(server)[-1] == "Prompt 4."


def test_a_lone_compact_boundary_does_not_swallow_the_next_prompt(home, server, tmp_path):
    """Sonnet L2: a ``compact_boundary`` with no summary after it (the next row is an ordinary
    prompt, not linked to it): that prompt's turn, after consent, is sent."""
    transcript = _on_off_on_with_secret(home, server, tmp_path)
    now = time.time()
    _append_rows(transcript, [{"type": "system", "subtype": "compact_boundary", "timestamp": iso(now),
                               "sessionId": "session-simple", "uuid": "lone-boundary", "parentUuid": None,
                               "logicalParentUuid": "assistant-new-2", "content": "Conversation compacted"}])
    append_turn(transcript, 3, now + 1)
    traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 3."]
    assert "SECRET-WHILE-OFF" not in _all_bodies(server)


# --------------------------------------------------------------------------- review round 5: subagent transcripts (Opus M2)


def _nested_with(tmp_path: Path, prepend: list[dict]) -> Path:
    shutil.copytree(PARITY / "fixtures" / "upstream" / "nested_subagents", tmp_path / "n")
    agent = tmp_path / "n" / "transcript" / "subagents" / "agent-outer-agent.jsonl"
    agent.write_text("".join(json.dumps(r) + "\n" for r in prepend) + agent.read_text())
    return tmp_path / "n" / "transcript.jsonl"


def _nested_spans(tmp_path: Path, transcript: Path, not_before: float | None) -> list[dict]:
    hook = traces.load_hook({}, tmp_path / f"state-{not_before}")
    spans = []
    for event in ("Stop", "SessionEnd"):
        spans += traces.collect_spans(hook, "session-nested", transcript, event == "SessionEnd", not_before)
    return spans


def test_a_subagent_transcript_never_sends_its_rows_from_before_consent(tmp_path):
    """Opus M2 (R11): a subagent launched after consent whose transcript starts with rows copied
    from an earlier conversation (their original, pre-consent times): those turns are left out
    of its spans and of its later turns' history; the rest of the subagent is sent as before."""
    copied = [
        {"type": "user", "timestamp": "2025-12-01T00:00:00.000Z", "sessionId": "session-nested", "agentId": "outer-agent",
         "uuid": "copied-u", "message": {"role": "user", "content": "PRE-CONSENT-SECRET copied from the parent"}},
        {"type": "assistant", "timestamp": "2025-12-01T00:00:01.000Z", "sessionId": "session-nested",
         "agentId": "outer-agent", "uuid": "copied-a", "requestId": "req-copied",
         "message": {"id": "msg-copied", "role": "assistant", "model": "claude-test",
                     "content": [{"type": "text", "text": "PRE-CONSENT-REPLY"}], "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]
    cutoff = time.mktime(time.strptime("2026-01-01T00:00:00", "%Y-%m-%dT%H:%M:%S")) - time.timezone
    text = json.dumps(_nested_spans(tmp_path / "a", _nested_with(tmp_path / "a", copied), cutoff))
    assert "PRE-CONSENT" not in text
    clean = _nested_spans(tmp_path / "b", _nested_with(tmp_path / "b", []), cutoff)
    assert text == json.dumps(clean)  # nothing else changed: the same spans as without the copied rows
    assert any(s["name"] == "Subagent LLM Call" for s in clean)
    assert json.dumps(clean) == json.dumps(_nested_spans(tmp_path / "c", _nested_with(tmp_path / "c", []), None))


# --------------------------------------------------------------------------- review round 6: watermark never lowered (Sonnet H1)


def test_merging_a_side_record_never_lowers_a_later_watermark(home):
    """Sonnet H1: a mark from before the stored watermark (machine and session) leaves it as is."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    tag = traces._session_tag("session-simple")
    traces.otel.write_json(traces.consent_path(), {"not_before": now - 1, "sessions": {tag: now - 1}})
    traces.write_mark(now - 50)
    traces.write_mark(now - 50, tag)
    with traces.consent_record() as data:
        pass
    assert data["not_before"] == now - 1 and data["sessions"][tag] == now - 1
    assert not list(traces.marks_dir().iterdir())


def test_a_bump_read_before_the_lock_wait_never_lowers_the_watermark(home):
    """Sonnet H1: ``now`` read before waiting for the lock, while another holder stored a later
    value: the later value stays (machine-wide and per session)."""
    traces.private_dir(traces.traces_dir())
    later = time.time() - 0.5
    tag = traces._session_tag("session-simple")
    traces.otel.write_json(traces.consent_path(), {"not_before": later, "sessions": {tag: later}})
    assert traces.bump_watermark(None, now=later - 2) == later
    assert traces.bump_watermark("session-simple", now=later - 2) == later
    data = json.loads(traces.consent_path().read_text())
    assert data["not_before"] == later and data["sessions"][tag] == later


# --------------------------------------------------------------------------- review round 6: marks (Sonnet L1/L2, Opus L1/L2)


def test_a_closed_side_record_merged_after_a_reopen_closes_nothing_again(home):
    """Sonnet L1: a closed moment from before the reopen that already dated consent (merged
    late) does not set ``closed`` again; a closed moment after the reopen still does."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    traces.otel.write_json(traces.consent_path(), {"not_before": now - 10, "reopened_at": now - 5})
    traces.write_mark(now - 20, None, closed=True)
    with traces.consent_record() as data:
        pass
    assert not data.get("closed") and data["not_before"] == now - 10
    # the reopen dated consent before this closed moment: from the reopen (fail closed)
    traces.write_mark(now - 7, None, closed=True)
    with traces.consent_record() as data:
        pass
    assert not data.get("closed") and data["not_before"] == now - 5
    traces.write_mark(now - 1, None, closed=True)  # after the reopen: closed again
    with traces.consent_record() as data:
        pass
    assert data.get("closed") is True and data["closed_at"] == now - 1


def test_leaked_and_set_aside_files_in_the_marks_folder_are_swept(home):
    """Sonnet L2: files that are not marks (a temp file of a killed writer, an entry set aside)
    are deleted once older than MARK_JUNK_AGE; newer ones are left alone."""
    directory = traces.private_dir(traces.marks_dir())
    old, new = directory / ".mark-abc123", directory / ".mark-new456"
    old.write_text("{")
    new.write_text("{")
    stale = time.time() - traces.MARK_JUNK_AGE - 60
    os.utime(old, (stale, stale))
    with traces.consent_record() as data:
        pass
    assert not old.exists() and new.exists() and data == {}


def test_a_synchronous_holder_merges_many_marks_quickly_and_removes_a_bounded_number(home):
    """Opus L1: thousands of marks (a lock held for long) never make a prompt or Stop outlive its
    hook timeout: merged from their names only, at most MARKS_PER_HOLDER removed per synchronous
    holder; the rest are merged again (same result) and removed by later holders."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    tag = traces._session_tag("session-simple")
    count = 3000
    for i in range(count):
        traces.write_mark(now - 100 + i * 0.01, tag if i % 2 else None, closed=(i == count - 2))
    start = time.monotonic()
    with traces.consent_record(traces.PROMPT_LOCK_TIMEOUT) as data:
        pass
    took = time.monotonic() - start
    assert took < 1.5, took
    left = len(list(traces.marks_dir().iterdir()))
    assert left == count - traces.MARKS_PER_HOLDER
    assert data["not_before"] == pytest.approx(now - 100 + (count - 2) * 0.01)
    assert data["sessions"][tag] == pytest.approx(now - 100 + (count - 1) * 0.01) and data["closed"] is True
    with traces.consent_record() as again:  # the worker: every mark removed, nothing changed
        pass
    assert again == data and not list(traces.marks_dir().iterdir())


@posix_only
def test_an_entry_that_only_looks_like_a_mark_never_closes_every_firing(home, server, tmp_path):
    """Opus L2: a directory with a mark's name (or a mark that cannot be removed) is set aside,
    never counted as a closed check at every firing: later turns are still sent."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    traces.run(payload(transcript), sleep=no_sleep)
    forged = traces.private_dir(traces.marks_dir()) / f"{time.time_ns():020d}-c-m-0123abcd.json"
    forged.mkdir()
    traces.write_mark(time.time() - 3600)
    stuck = next(p for p in traces.marks_dir().iterdir() if p.is_file())
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == stuck.name:
            raise PermissionError("held open")
        return real_unlink(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        for n in (2, 3):
            append_turn(transcript, n, time.time() + 0.01)
            traces.run(payload(transcript), sleep=no_sleep)
    assert sent_prompts(server) == ["Say hello.", "Prompt 2.", "Prompt 3."]
    assert not forged.exists() and not stuck.exists()
    assert not [p for p in traces.marks_dir().iterdir() if traces.MARK_NAME.match(p.name)]


# --------------------------------------------------------------------------- review round 6: compaction, locks, layout (Sonnet M1, Opus N1/N2)


def test_a_summary_whose_boundary_has_no_logical_parent_is_sent_after_consent(home, server, tmp_path):
    """Sonnet M1: a boundary without ``logicalParentUuid`` (older Claude Code builds) in a
    session all after consent: the summary is upstream's turn, not the placeholder."""
    write_settings(home, server.url, consent=False)
    traces.bump_watermark(now=time.time() - 3600)
    transcript = tmp_path / "t.jsonl"
    now = time.time()
    append_turn(transcript, 1, now - 60)
    rows = _compaction(now - 30, "the user said hello")
    del rows[0]["logicalParentUuid"]
    _append_rows(transcript, rows)
    traces.run(payload(transcript), sleep=no_sleep)
    prompts = sent_prompts(server)
    assert prompts[0] == "Prompt 1." and traces.COMPACT_PLACEHOLDER not in prompts
    assert any(p.startswith(traces.COMPACT_TEXT) for p in prompts)


@posix_only
def test_lock_files_are_private_whoever_creates_them(tmp_path):
    """Opus N1: created outside private_umask (``announce``), a lock file is still 0600."""
    old = os.umask(0o022)
    try:
        with traces.file_lock(tmp_path / "locks" / "consent.lock", 1):
            pass
    finally:
        os.umask(old)
    assert (tmp_path / "locks" / "consent.lock").stat().st_mode & 0o777 == 0o600


def test_a_firing_that_starts_no_worker_starts_nothing_at_all(home, server, monkeypatch):
    """Opus N2: the clean-up of a layout that never shipped is gone: an off firing (Windows)
    starts no process, whatever folders are left under ``claude-traces/``."""
    write_settings(home, server.url)
    (traces.traces_root() / "state").mkdir(parents=True)
    _saved_transcript_option(home, False)
    started = []
    monkeypatch.setattr(traces, "is_windows", lambda: True)
    monkeypatch.setattr(traces.subprocess, "Popen", lambda *a, **kw: started.append(a))
    assert traces.hook_main() == 0 and traces.main(["cleanup"]) == 0
    assert started == [] and (traces.traces_root() / "state").exists()


# --------------------------------------------------------------------------- review round 6: own entry (Opus M1/L3)


def _install(monkeypatch, marketplace: str | None, edition: str = "forgebench"):
    root = Path("/x/.claude/plugins/cache") / marketplace / "forgebench" / "1.0.0" if marketplace else Path("/src/plugin")
    monkeypatch.setattr(traces.otel, "plugin_root", lambda: root)
    monkeypatch.setattr(traces.launcher, "manifest_default",
                        lambda key, real=traces.launcher.manifest_default: edition if key == "marketplace" else real(key))


def test_a_copy_installed_from_a_renamed_marketplace_reads_its_own_entry(home, server, monkeypatch):
    """Opus M1: prod installed from ``acme-tools``: its /config off is saved under
    ``forgebench@acme-tools``, and closes the gate at once."""
    _install(monkeypatch, "acme-tools")
    assert traces.otel.own_plugin_entry() == "forgebench@acme-tools"
    write_settings(home, server.url, pluginConfigs={"forgebench@acme-tools": {"options": {"transcript_traces": False}}})
    assert traces.cheap_state() == traces.SAVED_OFF and traces.gate()[1] == traces.MACHINE
    write_settings(home, server.url, pluginConfigs={
        "forgebench@acme-tools": {"options": {"transcript_traces": True, "forgebench_url": server.url}},
        "forgebench@forgebench-dev": {"options": {"transcript_traces": False,
                                                "forgebench_url": "https://dev.example.test"}},
    })
    assert traces.cheap_state() == traces.ON and traces.gate()[1] == traces.OPEN


@pytest.mark.parametrize("marketplace", ["forgebench", "acme-tools"])
def test_managed_transcript_off_closes_owned_gate(home, server, monkeypatch, marketplace):
    _install(monkeypatch, marketplace)
    entry = f"forgebench@{marketplace}"
    write_settings(home, server.url, pluginConfigs={entry: {"options": {"transcript_traces": True}}})
    traces.otel.write_json(home / "managed" / "managed-settings.json", {
        "pluginConfigs": {entry: {"options": {"transcript_traces": False}}},
    })
    assert traces.cheap_state() == traces.SAVED_OFF
    assert traces.gate()[1] == traces.MACHINE
    assert not traces.otel.transcript_traces(traces.read_settings())


@pytest.mark.parametrize("marketplace", ["forgebench", "forgebench-dev"])
def test_shared_static_control_leaves_transcript_capture_held(home, server, monkeypatch, marketplace):
    _install(monkeypatch, marketplace, edition=marketplace)
    configs = {
        "forgebench@forgebench": {"options": {"forgebench_url": server.url, "transcript_traces": False}},
        "forgebench@forgebench-dev": {"options": {"forgebench_url": server.url, "transcript_traces": True}},
    }
    value = write_settings(home, server.url, pluginConfigs=configs)
    traces.otel.record(value["env"])
    batch = traces.stash(traces.outbox_dir(server.endpoint, "sk_good"), b"{}")
    assert not traces.otel.transcript_ours(value)
    assert traces.gate()[1] in (traces.FOREIGN, traces.UNKNOWN)
    assert traces.cheap_state() in (traces.FOREIGN, traces.UNKNOWN)
    assert traces.run(payload(simple_transcript(home))) == 0
    assert batch.exists() and not server.requests


@pytest.mark.parametrize("other_url", [None, "invalid"])
@pytest.mark.parametrize("ours_saved", [False, True])
def test_static_exporter_with_unknown_other_control_leaves_queued_traces(home, server, monkeypatch, other_url,
                                                                      ours_saved):
    _install(monkeypatch, "forgebench")
    own = {"transcript_traces": False}
    other = {"transcript_traces": True}
    if ours_saved:
        own["forgebench_url"] = server.url
    if other_url:
        other["forgebench_url"] = other_url
    settings = write_settings(home, server.url, pluginConfigs={
        "forgebench@forgebench": {"options": own},
        "forgebench@forgebench-dev": {"options": other},
    })
    traces.otel.record(settings["env"])
    batch = traces.stash(traces.outbox_dir(server.endpoint, "sk_good"), b"{}")
    assert traces.run(payload(simple_transcript(home))) == 0
    assert batch.exists() and not server.requests
    assert traces.gate()[1] in (traces.FOREIGN, traces.UNKNOWN)


def test_two_prod_installs_each_read_their_own_entry(home, server, monkeypatch):
    """Opus M1 (A2): ``forgebench@forgebench`` on and ``forgebench@forgebench-cli`` off: the copy
    installed from ``forgebench-cli`` is off; the one from ``forgebench`` reads its own on."""
    configs = {"forgebench@forgebench": {"options": {"transcript_traces": True}},
               "forgebench@forgebench-cli": {"options": {"transcript_traces": False}}}
    write_settings(home, server.url, pluginConfigs=configs)
    _install(monkeypatch, "forgebench-cli")
    assert traces.option_state("transcript_traces", traces.read_settings()) == traces.SAVED_OFF
    assert traces.gate()[1] == traces.FOREIGN  # the static exporter has no installation identity
    _install(monkeypatch, "forgebench")
    assert traces.option_state("transcript_traces", traces.read_settings()) == traces.ON
    assert traces.gate()[1] == traces.FOREIGN


def test_without_its_own_entry_a_saved_off_elsewhere_closes_unless_another_edition_saved_it(home, server, monkeypatch):
    """Opus M1: outside an install folder (``--plugin-dir``) and no ``forgebench@forgebench``
    entry: an off saved under an unknown marketplace closes (fail closed); one saved by the
    dev or staging edition does not."""
    _install(monkeypatch, None)
    assert traces.otel.own_plugin_entry() == "forgebench@forgebench"
    write_settings(home, server.url, pluginConfigs={"forgebench@acme-tools": {"options": {"transcript_traces": False}}})
    assert traces.cheap_state() == traces.SAVED_OFF and traces.gate()[1] == traces.MACHINE
    write_settings(home, server.url, pluginConfigs={
        "forgebench@forgebench-dev": {"options": {"transcript_traces": False}},
        "forgebench@forgebench-staging": {"options": {"transcript_traces": False}}})
    assert traces.option_state("transcript_traces", traces.read_settings()) == traces.ON
    assert traces.gate()[1] == traces.FOREIGN  # neither other entry can identify the static exporter
    _install(monkeypatch, None, edition="forgebench-dev")  # the dev edition: prod's off is another edition's
    write_settings(home, server.url, pluginConfigs={"forgebench@forgebench": {"options": {"transcript_traces": False}}})
    assert "transcript_traces" not in traces.otel.installation(traces.read_settings())[1]


# --------------------------------------------------------------------------- final round (review 6 lows)


def test_off_saved_while_a_worker_runs_sends_nothing(home, server, tmp_path, monkeypatch):
    """Opus L3: /config saves off after the worker found the gate open, and a prompt is typed
    while off: the settings are read again before the outbox is sent, so nothing goes."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    real = traces.collect

    def collect(hook, session_id, path, end, mark):
        _saved_transcript_option(home, False)
        append_turn(transcript, 2, time.time())
        transcript.write_text(transcript.read_text().replace("Prompt 2.", "SECRET-WHILE-OFF"))
        return real(hook, session_id, path, end, mark)

    monkeypatch.setattr(traces, "collect", collect)
    traces.run(payload(transcript), sleep=no_sleep)
    assert server.requests == []
    assert not traces.outbox_dir(server.url, "sk_good").exists() or not traces._batch_files(
        traces.outbox_dir(server.url, "sk_good"))


def test_off_saved_before_the_session_lock_reads_no_transcript(home, server, tmp_path, monkeypatch):
    """Opus L3: switched off between the worker's first check and the session lock: the
    transcript is not read at all."""
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    real_lock = traces.file_lock
    read = []

    @contextlib.contextmanager
    def file_lock(path, timeout):
        if path.name.startswith("session-"):
            _saved_transcript_option(home, False)
        with real_lock(path, timeout):
            yield

    monkeypatch.setattr(traces, "file_lock", file_lock)
    monkeypatch.setattr(traces, "collect", lambda *a, **kw: read.append(a) or ([], lambda: None))
    traces.run(payload(transcript), sleep=no_sleep)
    assert read == [] and server.requests == []


def test_a_reopen_ahead_of_the_clock_does_not_supersede_a_later_closed_moment(home):
    """Opus L1: ``reopened_at`` stored ahead of the clock (it stepped back after the reopen)
    supersedes nothing: a moment found closed now still closes the gate."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    traces.otel.write_json(traces.consent_path(), {"not_before": now - 10, "reopened_at": now + 3600})
    traces.write_mark(now - 1, None, closed=True)  # found closed now, "before" the stored reopen
    with traces.consent_record() as data:
        pass
    assert data.get("closed") is True


def test_close_then_reopen_then_an_older_closed_mark_closes_nothing(home, monkeypatch):
    """Sonnet L1 (end to end): closed, reopened by ``watermark()``, then a closed side record
    from before the reopen is merged late: it does not close the gate again."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    traces.otel.write_json(traces.consent_path(), {"not_before": now - 100})
    traces.bump_watermark(None, now=now - 50, closed=True)
    assert json.loads(traces.consent_path().read_text())["closed"] is True
    traces.watermark("session-simple")  # open check: reopens
    assert not json.loads(traces.consent_path().read_text()).get("closed")
    traces.write_mark(now - 20, None, closed=True)
    with traces.consent_record() as data:
        pass
    assert not data.get("closed")


def test_a_bump_named_in_the_future_is_stored_at_most_at_the_clock(home):
    """Sonnet low: ``_apply_bump`` clamps a future moment to the clock before storing it."""
    traces.private_dir(traces.traces_dir())
    traces.otel.write_json(traces.consent_path(), {"not_before": 0})
    traces.bump_watermark(None, now=time.time() + 3600)
    traces.bump_watermark("session-simple", now=time.time() + 3600)
    data = json.loads(traces.consent_path().read_text())
    assert data["not_before"] <= time.time()
    assert all(value <= time.time() for value in data["sessions"].values())


def test_sessions_are_pruned_once_per_merge_not_per_mark(home, monkeypatch):
    """Opus L4: merging many session marks prunes the session table once (linear), not once per
    mark (quadratic)."""
    traces.private_dir(traces.traces_dir())
    now = time.time()
    traces.otel.write_json(traces.consent_path(), {"not_before": 0})
    count = 300
    for index in range(count):
        tag = hashlib.sha256(str(index).encode()).hexdigest()[:16]
        traces.write_mark(now - index, tag)
    calls = []
    real = traces._number
    monkeypatch.setattr(traces, "_number", lambda value: calls.append(1) or real(value))
    with traces.consent_record() as data:
        pass
    assert len(data["sessions"]) == count
    assert len(calls) < 3 * count


@pytest.mark.parametrize("name", [
    "00000000000000000001-c-m-0123abcd.json\n",  # trailing newline
    "\uff10" * 20 + "-c-m-0123abcd.json",  # fullwidth digits
    "\u0661" * 20 + "-c-m-0123abcd.json",  # Arabic-Indic digits
])
def test_mark_names_are_ascii_and_end_exactly(name):
    """Opus nit: only ASCII digits, and nothing after ``.json``."""
    assert traces.MARK_NAME.match(name) is None
    assert traces.MARK_NAME.match("00000000000000000001-c-m-0123abcd.json")


@pytest.mark.skipif(not hasattr(os, "fchmod"), reason="POSIX (or Python 3.13+ on Windows)")
def test_file_lock_sets_the_mode_on_the_opened_file_not_the_path(tmp_path, monkeypatch):
    """Opus nit: 0600 is set through the open descriptor (``fchmod``), never by path."""
    path = tmp_path / "locks" / "x.lock"
    path.parent.mkdir(mode=0o700)
    path.write_text("")
    os.chmod(path, 0o644)
    by_path = []
    real = os.chmod
    monkeypatch.setattr(traces.os, "chmod", lambda p, *a, **kw: by_path.append(str(p)) or real(p, *a, **kw))
    with traces.file_lock(path, 1.0):
        pass
    assert str(path) not in by_path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
