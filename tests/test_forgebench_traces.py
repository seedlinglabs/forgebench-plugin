"""Tests for ``scripts/forgebench_traces.py``: the Stop/SessionEnd trace hook (FB-2166).

Covers: deterministic, byte-identical bodies; resends from the outbox; held async turns,
fork de-duplication, continuation across Stop firings, thinking and skills (on the parity
fixtures in tests/langfuse_parity/); the sender against a loopback fake server (200,
200 + rejectedSpans, 401, 413, 429, 5xx, timeout, stash then resend); the on/off gate; the
hook returning at once and detaching (POSIX, as a subprocess) and the Windows branch (mocked).
"""

from __future__ import annotations

import io
import json
import os
import shutil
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
    monkeypatch.setenv("FORGEBENCH_MANAGED_SETTINGS", str(tmp_path / "managed" / "managed-settings.json"))
    monkeypatch.delenv("FORGEBENCH_CLAUDE_SETTINGS", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_TELEMETRY", "true")
    traces._log = None
    return tmp_path


def write_settings(home: Path, url: str, traces_on: bool = True, **extra) -> dict:
    env = traces.otel.apply_env({}, url, "sk_good", "dev@example.com", "dev-1", traces_on)
    value = {"env": env, **extra}
    (home / "claude").mkdir(parents=True, exist_ok=True)
    (home / "claude" / "settings.json").write_text(json.dumps(value))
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
    assert outcome == ("sent", "")
    req = server.requests[0]
    assert req["path"] == OTLP + "/v1/traces"
    assert req["headers"]["authorization"] == "Bearer sk_good"
    assert req["headers"]["x-forgebench-device-id"] == "dev-1"
    assert req["headers"]["content-type"] == "application/json"


def test_post_200_with_rejected_spans_is_reported_not_retried(server):
    server.script = [(200, {"partialSuccess": {"rejectedSpans": "3", "errorMessage": "span id conflict"}})]
    assert traces.post(server.endpoint, "k", "d", b"{}") == ("sent", "3 span(s) rejected: span id conflict")


@pytest.mark.parametrize("status, outcome", [(401, "drop"), (403, "drop"), (409, "drop"), (413, "drop"),
                                             (429, "retry"), (500, "retry"), (503, "retry")])
def test_post_errors(server, status, outcome):
    server.script = [(status, {"detail": "nope"})]
    got, detail = traces.post(server.endpoint, "k", "d", b"{}")
    assert got == outcome and detail.startswith(f"HTTP {status}")


def test_post_timeout_and_unreachable_are_retried(server, monkeypatch):
    server.script = [(200, "sleep:1.5")]
    monkeypatch.setattr(traces, "POST_TIMEOUT", 0.3)
    assert traces.post(server.endpoint, "k", "d", b"{}")[0] == "retry"
    assert traces.post("http://127.0.0.1:9/v1/telemetry/otlp/v1/traces", "k", "d", b"{}")[0] == "retry"


def test_retry_backs_off_then_succeeds(server):
    server.script = [(503, {}), (429, {}), (200, {})]
    waits = []
    assert traces.send_with_retry(server.endpoint, "k", "d", b"{}", sleep=waits.append) == ("sent", "")
    assert waits == list(traces.BACKOFF) and len(server.requests) == 3


def test_stash_then_resend_byte_identical(home, server):
    endpoint = server.endpoint
    bodies = [b'{"a":1}', b'{"b":"\xc3\xa9"}']
    for body in bodies:
        traces.stash(traces.outbox_dir(endpoint), body)
    server.script = [(503, {})] * 3  # first batch fails all attempts: both stay
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 0
    assert len(list(traces.outbox_dir(endpoint).glob("*.json"))) == 2
    assert [r["body"] for r in server.requests] == [bodies[0]] * 3
    server.requests.clear()
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 2  # next run: resent as stashed
    assert [r["body"] for r in server.requests] == bodies
    assert not list(traces.outbox_dir(endpoint).glob("*.json"))


def test_refused_batches_are_dropped_and_logged_once(home, server):
    endpoint = server.endpoint
    traces.stash(traces.outbox_dir(endpoint), b"{}")
    server.script = [(401, {"detail": "bad key"})]
    assert traces.drain(endpoint, "k", "d", sleep=no_sleep) == 1
    assert len(server.requests) == 1 and not list(traces.outbox_dir(endpoint).glob("*.json"))
    log = (traces.traces_dir() / "forgebench_traces.log").read_text()
    assert log.count("refused, not resent: HTTP 401") == 1 and "Bearer" not in log


def test_outbox_is_per_endpoint_and_pruned(home):
    a, b = traces.outbox_dir("https://a.example/x"), traces.outbox_dir("https://b.example/x")
    assert a != b
    old = traces.stash(a, b"{}")
    os.utime(old, (0, 0))
    for _ in range(3):
        traces.stash(a, b"{}")
        time.sleep(0.001)
    original = traces.OUTBOX_MAX_FILES
    traces.OUTBOX_MAX_FILES = 2
    try:
        traces.prune(a)
    finally:
        traces.OUTBOX_MAX_FILES = original
    assert len(list(a.glob("*.json"))) == 2 and not old.exists()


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
    write_settings(home, server.url, pluginConfigs={"forgebench@x": {"options": {"telemetry": False}}})
    assert traces.traces_target() is None  # switched off in the settings file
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


def test_worker_stashes_when_the_server_is_down_and_resends_next_firing(home, server, tmp_path):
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
    import hashlib
    lock = traces.traces_dir() / "locks" / f"session-{hashlib.sha256(b'session-simple').hexdigest()[:16]}.lock"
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


def _hook_env(home: Path, telemetry: str = "true") -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_PLUGIN_OPTION_", "FORGEBENCH_"))}
    env.update({"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / "claude"),
                "FORGEBENCH_STATE_DIR": str(home / "state"), "CLAUDE_PLUGIN_OPTION_TELEMETRY": telemetry,
                "FORGEBENCH_MANAGED_SETTINGS": str(home / "managed" / "managed-settings.json")})
    return env


@posix_only
def test_hook_returns_at_once_and_the_detached_worker_sends(home, server, tmp_path):
    write_settings(home, server.url)
    server.script = [(200, "sleep:2")]  # a slow server must not hold the hook
    transcript = simple_transcript(tmp_path)
    start = time.monotonic()
    proc = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=json.dumps(payload(transcript)).encode(),
                          env=_hook_env(home), capture_output=True, timeout=20)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0 and proc.stdout == b"" and proc.stderr == b""
    assert elapsed < 1.0, elapsed
    deadline = time.monotonic() + 15
    while not server.requests and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.requests and json.loads(server.requests[0]["body"])["resourceSpans"]


@posix_only
def test_hook_with_telemetry_off_starts_nothing(home, server, tmp_path):
    write_settings(home, server.url)
    transcript = simple_transcript(tmp_path)
    proc = subprocess.run([sys.executable, str(SCRIPT), "hook"], input=json.dumps(payload(transcript)).encode(),
                          env=_hook_env(home, "false"), capture_output=True, timeout=20)
    assert proc.returncode == 0 and proc.stdout == b""
    time.sleep(0.5)
    assert server.requests == [] and not (home / "state" / "claude-traces").exists()


def test_copilot_without_arguments_is_quiet(monkeypatch):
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
