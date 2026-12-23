#!/usr/bin/env python3
"""Send each Claude Code turn to Forgebench as Langfuse-shaped trace spans (FB-2166).

Usage (what ``hooks/hooks.json`` runs on ``Stop`` and ``SessionEnd``, exec form)::

    forgebench_traces.py hook

A turn looks in Forgebench exactly as the official Langfuse Claude Code plugin
(langfuse/claude-observability-plugin) shows it: its transcript parser and turn assembly are
vendored unchanged in ``_vendor/langfuse_claude_code/`` (prompt, every model call with its
input history, thinking and token usage, every tool call with input and output, subagents,
skills, async agents, levels and timings from the transcript). The Langfuse SDK is replaced
by ``forgebench_langfuse_otlp.py``, which produces the same spans, and the spans go to
``<forgebench>/v1/telemetry/otlp/v1/traces`` as OTLP/JSON with the plugin's reporting key.

Opt-in on top of telemetry: runs only while the plugin's Telemetry setting is on, trace capture
is on (``/forgebench:telemetry``, ``forgebench_otel.py traces on|off``) and the plugin's
Full-transcript traces setting (``transcript_traces``, default off) is on. With that setting on,
the session-start hook turns Claude Code's own trace export off; with it off, Claude Code's own
(FB-911) traces are exported as before and this hook sends nothing. Never both: the hook is also
silent while the running session still exports traces itself. Never sent: a user id (the server
takes it from the key), images, Langfuse keys, and the metadata in ``DROPPED_METADATA`` (working
directory, project, git branch, transcript paths, host).

Size: at most MAX_BATCH_SPANS spans and MAX_BATCH_BYTES bytes per request. A generation's input
history over MAX_FIELD_CHARS characters loses its oldest messages (leading system messages and
the newest message stay), so its JSON stays valid; the number dropped is sent as metadata
``history_trimmed``. The receiver applies the same rule. A span still too large for a request
on its own is left out and logged.

The hook returns at once. POSIX: a double fork (like ``forgebench_sync_launcher.py``) so the
work survives the hook's process tree being killed; Windows: a detached child process. The
worker takes a per-session lock, reads only the new part of the transcript (upstream's state:
offset, emitted observations, held async turns), stashes each batch, then posts it. A batch
that could not be delivered (network error, 5xx, 429) or whose key was refused (401: a key can
be issued again) stays stashed for up to OUTBOX_MAX_AGE and is sent again, byte for byte, by a
later run; other 4xx answers drop it (logged once). Span ids are deterministic, so a resend
never conflicts. It never fails the hook: every outcome is exit status 0 and nothing is printed.

Windows: the hook entry is the same as the plugin's other hooks (``${CLAUDE_PLUGIN_ROOT}/scripts/
<script>.py`` run directly, which needs Python registered for ``.py`` files); the detached
worker and the ``msvcrt`` lock are covered by tests with mocks only, not on a Windows machine.

Python 3.10+, stdlib only.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterator

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import forgebench_langfuse_otlp as otlp  # noqa: E402  (same directory)
import forgebench_otel as otel  # noqa: E402  (settings, key, device id, state dir)

launcher = otel.launcher
VENDORED_HOOK = HERE / "_vendor" / "langfuse_claude_code" / "langfuse_hook.py"

TRACES_SUFFIX = "/v1/traces"  # appended to the OTLP base Claude Code's own export uses
SOURCE_ATTR, SOURCE = "forgebench.source", "claude-code-hook"
DEVICE_ATTR, DEVICE_HEADER = "forgebench.device.id", "x-forgebench-device-id"
USER_AGENT = "forgebench-plugin-traces"
MAX_BATCH_SPANS = 500  # the receiver takes at most 500 hook spans per request
MAX_BATCH_BYTES = 4 * 1024 * 1024  # uncompressed; the receiver caps hook requests at 8 MiB
# Per field, in characters (as the receiver counts them). A generation's input history over it
# loses its oldest messages here, by the same rule as the receiver, so the JSON stays valid.
MAX_FIELD_CHARS = 64_000
INPUT_ATTR = "langfuse.observation.input"
TYPE_ATTR = "langfuse.observation.type"
METADATA_PREFIX = "langfuse.observation.metadata."
TRIMMED_ATTR = METADATA_PREFIX + "history_trimmed"
# Metadata never sent (the receiver drops the same keys): local paths, host and identity.
DROPPED_METADATA = frozenset({
    "cwd", "project", "git_branch", "transcript_path", "subagent_transcript_path",
    "session_id", "parent_trace_id", "parent_span_id", "hostname", "host", "user_id", "user_email",
})
POST_TIMEOUT = 10.0
NATIVE_PROCESS_KEYS = ("OTEL_TRACES_EXPORTER", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA")
BACKOFF = (0.5, 2.0)  # waits before the 2nd and 3rd attempt (network errors, 5xx, 429)
SESSION_LOCK_TIMEOUT = 60.0
OUTBOX_LOCK_TIMEOUT = 60.0
OUTBOX_MAX_FILES = 500
OUTBOX_MAX_AGE = 7 * 24 * 3600
PAYLOAD_LIMIT = launcher.PAYLOAD_LIMIT
PAYLOAD_WAIT = launcher.PAYLOAD_WAIT

_log: logging.Logger | None = None


# --------------------------------------------------------------------------- paths and logging


def traces_dir() -> Path:
    return otel.state_dir() / "claude-traces"


def outbox_dir(endpoint: str) -> Path:
    """One stash per endpoint, so a batch is only ever resent to where it was meant to go."""
    return traces_dir() / "outbox" / hashlib.sha256(endpoint.encode()).hexdigest()[:16]


def log(message: str) -> None:
    """Append to ``claude-traces/forgebench_traces.log`` (rotated). Never a key or content."""
    global _log
    try:
        if _log is None:
            traces_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
            logger = logging.getLogger("forgebench_traces")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
            handler = RotatingFileHandler(str(traces_dir() / "forgebench_traces.log"), maxBytes=1_000_000,
                                          backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger.addHandler(handler)
            _log = logger
        _log.info(message)
    except Exception:  # noqa: BLE001 - logging must never fail the hook
        pass


# --------------------------------------------------------------------------- gate


def traces_target() -> tuple[str, str, str] | None:
    """``(endpoint, key, device_id)`` when this machine may send traces, else None.

    Needs the plugin's Telemetry setting on (and not switched off in the settings file), its
    Full-transcript traces setting on (likewise), the plugin's own exporter in Claude Code's
    settings with trace capture on through the hook (Claude Code's own trace export off), the
    same in this session's environment, and a reporting key. Never both at once: while Claude
    Code exports traces itself, in the settings or in this running session, the hook is silent."""
    value = launcher.option("telemetry")
    if (value or "false").strip().lower() not in launcher.SYNC_ON:
        return None
    try:
        settings = otel.read_json(otel.settings_path())
    except otel.Refused:
        return None
    if otel.telemetry_switched_off(settings) or not otel.transcript_traces(settings):
        return None
    env = otel.env_of(settings)
    if otel.exporter_status(env) != "ours" or not otel.hook_traces(env):
        return None  # off, or Claude Code exports traces itself: never send a turn twice
    if native_traces_in_session():
        return None  # this session started with Claude Code's own trace export on
    base = env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")
    url = launcher.sync_url(base.removesuffix(otel.OTEL_SUFFIX))
    if not url:
        log("traces skipped: the telemetry endpoint is not https (or loopback http)")
        return None
    key = otel.current_key(settings)
    if not key:
        log("traces skipped: no reporting key on this machine (turn Telemetry off and on to sign in again)")
        return None
    return url + otel.OTEL_SUFFIX + TRACES_SUFFIX, key, otel.device_id()


def native_traces_in_session(environ: dict | None = None) -> bool:
    """Claude Code applies its settings' ``env`` when a session starts and hooks inherit it: a
    session started before the switch to Full-transcript traces still exports traces itself."""
    environ = os.environ if environ is None else environ
    return (environ.get("OTEL_TRACES_EXPORTER", "").strip().lower() == "otlp"
            or environ.get("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "").strip() == "1")


# --------------------------------------------------------------------------- spans


def load_hook(options: dict | None = None, state: Path | None = None) -> Any:
    """A fresh instance of the vendored Langfuse hook, configured through
    ``forgebench_langfuse_otlp.OPTIONS`` (never the environment)."""
    state = state or traces_dir() / "state"
    state.mkdir(parents=True, exist_ok=True)
    otlp.OPTIONS.clear()
    otlp.OPTIONS.update(otlp.DEFAULT_OPTIONS)
    otlp.OPTIONS.update(options or {})
    otlp.OPTIONS["CC_LANGFUSE_STATE_DIR"] = str(state)
    otlp.OPTIONS["CC_LANGFUSE_CAPTURE_IMAGES"] = "false"  # never images
    name = f"forgebench_vendored_langfuse_hook_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, VENDORED_HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hook_config(hook: Any) -> Any:
    """Upstream's ``get_langfuse_config`` without keys and without a user id."""
    trace_seed = hook._opt("CC_LANGFUSE_TRACE_SEED") or None
    parent_trace_id, parent_span_id = hook.get_parent_trace_context_from_env()
    if parent_trace_id is not None:
        trace_seed = None
    return hook.LangfuseConfig(public_key="", secret_key="", host="", user_id=None, trace_seed=trace_seed,
                               parent_trace_id=parent_trace_id, parent_span_id=parent_span_id)


def collect_spans(hook: Any, session_id: str, transcript: Path, session_end: bool) -> list[dict]:
    """One hook firing: the spans upstream would export now, encoded as OTLP/JSON spans."""
    client = hook.Langfuse()
    hook.emit_new_turns_from_transcript(client, hook_config(hook), session_id, transcript,
                                        flush_deferred_agent_turns=session_end)
    return [prepare_span(otlp.encode_span(span)) for span in client.finished_spans]


def _string_attr(span: dict, key: str) -> str | None:
    for attr in span["attributes"]:
        if attr["key"] == key:
            value = attr["value"].get("stringValue")
            return value if isinstance(value, str) else None
    return None


def trim_history(text: str, cap: int = MAX_FIELD_CHARS) -> tuple[str, int]:
    """A generation's input history (a JSON list of chat messages) cut to ``cap`` characters by
    dropping its oldest messages: leading ``system`` messages and the newest message are always
    kept, the JSON stays valid and is re-serialised exactly as the SDK serialises (``json.dumps``
    defaults). Returns ``(text, number of messages dropped)``; text that fits, is not a JSON
    list, or still does not fit with only the newest message left is returned with what could
    be dropped (0 when nothing). Deterministic, so a resend stays byte-identical."""
    if len(text) <= cap:
        return text, 0
    try:
        messages = json.loads(text)
    except ValueError:
        return text, 0
    if not isinstance(messages, list) or len(messages) < 2:
        return text, 0
    lead = 0
    while lead < len(messages) - 1 and isinstance(messages[lead], dict) and messages[lead].get("role") == "system":
        lead += 1
    sizes = [len(json.dumps(m)) for m in messages]
    total = 2 + sum(sizes) + 2 * (len(messages) - 1)  # "[" + items joined by ", " + "]"
    dropped = 0
    while total > cap and lead + dropped < len(messages) - 1:
        total -= sizes[lead + dropped] + 2
        dropped += 1
    if not dropped:
        return text, 0
    return json.dumps(messages[:lead] + messages[lead + dropped:]), dropped


def prepare_span(span: dict) -> dict:
    """What leaves the machine: no local-path or identity metadata (``DROPPED_METADATA``), and a
    generation's input history within ``MAX_FIELD_CHARS`` (oldest messages dropped, their count
    in ``langfuse.observation.metadata.history_trimmed``)."""
    span["attributes"] = [a for a in span["attributes"]
                          if not (a["key"].startswith(METADATA_PREFIX)
                                  and a["key"][len(METADATA_PREFIX):] in DROPPED_METADATA)]
    if _string_attr(span, TYPE_ATTR) == "generation":
        text = _string_attr(span, INPUT_ATTR)
        if text is not None:
            trimmed, dropped = trim_history(text)
            if dropped:
                for attr in span["attributes"]:
                    if attr["key"] == INPUT_ATTR:
                        attr["value"] = {"stringValue": trimmed}
                span["attributes"].append({"key": TRIMMED_ATTR, "value": otlp.any_value(dropped)})
    return span


def resource_attributes(device: str, session_id: str) -> dict:
    instance = uuid.UUID(hashlib.sha256(f"{device}:{session_id}".encode()).hexdigest()[:32], version=4)
    return {**otlp.sdk_resource_attributes(str(instance)),
            SOURCE_ATTR: SOURCE, DEVICE_ATTR: device, "session.id": session_id}


def encode_body(spans: list[dict], resource: dict) -> bytes:
    return json.dumps(otlp.encode_request(spans, resource), separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def batches(spans: list[dict], resource: dict) -> list[bytes]:
    """Request bodies, in span order, each at most MAX_BATCH_SPANS spans and MAX_BATCH_BYTES
    bytes. A span that cannot fit in a request on its own (after ``prepare_span``) is left out
    and logged: a request over the cap is never sent."""
    out: list[bytes] = []
    current: list[dict] = []
    empty = len(encode_body([], resource))
    size = empty
    for span in spans:
        span_size = len(json.dumps(span, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + 1
        if empty + span_size > MAX_BATCH_BYTES:
            log(f"span {span.get('name')!r} left out: {span_size} bytes, over the {MAX_BATCH_BYTES}-byte request cap")
            continue
        if current and (len(current) >= MAX_BATCH_SPANS or size + span_size > MAX_BATCH_BYTES):
            out.append(encode_body(current, resource))
            current, size = [], empty
        current.append(span)
        size += span_size
    if current:
        out.append(encode_body(current, resource))
    return out


# --------------------------------------------------------------------------- locks


def is_windows() -> bool:
    return os.name == "nt"


@contextlib.contextmanager
def file_lock(path: Path, timeout: float) -> Iterator[None]:
    """Exclusive lock on ``path``: ``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows.
    Raises TimeoutError when it is not acquired within ``timeout`` seconds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        deadline = time.monotonic() + timeout
        if is_windows():
            import msvcrt
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"lock {path.name} busy") from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                handle.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"lock {path.name} busy") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


# --------------------------------------------------------------------------- outbox and sender


def stash(directory: Path, body: bytes) -> Path:
    """Write a batch to the outbox (0600, atomic). Name: arrival order + content hash."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / f"{time.time_ns():020d}-{hashlib.sha256(body).hexdigest()[:16]}.json"
    fd, tmp = tempfile.mkstemp(prefix=".stash-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def prune(directory: Path, now: float | None = None) -> None:
    """Drop stashed batches older than OUTBOX_MAX_AGE, and the oldest beyond OUTBOX_MAX_FILES."""
    now = time.time() if now is None else now
    try:
        files = sorted(directory.glob("*.json"))
    except OSError:
        return
    keep = []
    for path in files:
        try:
            if now - path.stat().st_mtime > OUTBOX_MAX_AGE:
                path.unlink()
                log(f"dropped stashed batch {path.name}: older than {OUTBOX_MAX_AGE // 86400} days")
                continue
        except OSError:
            continue
        keep.append(path)
    for path in keep[: max(0, len(keep) - OUTBOX_MAX_FILES)]:
        with contextlib.suppress(OSError):
            path.unlink()
            log(f"dropped stashed batch {path.name}: outbox over {OUTBOX_MAX_FILES} batches")


def post(endpoint: str, key: str, device: str, body: bytes, timeout: float | None = None) -> tuple[str, str]:
    """One POST. Returns ``(outcome, detail)``: ``sent`` (2xx; detail names rejected spans, if
    any), ``hold`` (401: the key may be re-issued, so the batch waits in the outbox, up to
    OUTBOX_MAX_AGE), ``drop`` (other 4xx except 429: resending the same bytes cannot help) or
    ``retry`` (network error, timeout, 5xx, 429)."""
    request = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
        DEVICE_HEADER: device,
        "User-Agent": USER_AGENT,
    })
    kwargs = {"context": ssl.create_default_context()} if endpoint.startswith("https:") else {}
    try:
        with urllib.request.urlopen(request, timeout=timeout or POST_TIMEOUT, **kwargs) as response:  # noqa: S310 - checked URL
            text = response.read(1 << 20)
    except urllib.error.HTTPError as exc:
        reason = _error_text(exc)
        if exc.code == 429 or exc.code >= 500:
            return "retry", f"HTTP {exc.code}{reason}"
        if exc.code == 401:
            return "hold", f"HTTP {exc.code}{reason}"
        return "drop", f"HTTP {exc.code}{reason}"
    except Exception as exc:  # noqa: BLE001 - URLError, timeouts, connection resets, TLS errors
        return "retry", f"{type(exc).__name__}"
    try:
        answer = json.loads(text or b"{}")
    except ValueError:
        answer = {}
    partial = answer.get("partialSuccess") if isinstance(answer, dict) else None
    if isinstance(partial, dict):
        try:
            rejected = int(partial.get("rejectedSpans") or 0)
        except (TypeError, ValueError):
            rejected = 0
        message = str(partial.get("errorMessage") or "")[:300]
        if rejected or message:
            return "sent", f"{rejected} span(s) rejected: {message}".rstrip(": ")
    return "sent", ""


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        text = exc.read(300).decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        text = ""
    return f": {text}" if text else ""


def send_with_retry(endpoint: str, key: str, device: str, body: bytes,
                    sleep=time.sleep) -> tuple[str, str]:
    outcome, detail = post(endpoint, key, device, body)
    for wait in BACKOFF:
        if outcome != "retry":
            break
        sleep(wait)
        outcome, detail = post(endpoint, key, device, body)
    return outcome, detail


def drain(endpoint: str, key: str, device: str, sleep=time.sleep) -> int:
    """Send every stashed batch for ``endpoint``, oldest first, each byte for byte as stashed.
    Stops at the first batch that still cannot be delivered or whose key was refused (it and the
    rest stay stashed, until OUTBOX_MAX_AGE).
    Returns the number of batches that left the outbox."""
    directory = outbox_dir(endpoint)
    prune(directory)
    done = 0
    for path in sorted(directory.glob("*.json")):
        try:
            body = path.read_bytes()
        except OSError:
            continue
        outcome, detail = send_with_retry(endpoint, key, device, body, sleep=sleep)
        if outcome == "retry":
            log(f"batch {path.name} kept for the next run: {detail}")
            break
        if outcome == "hold":  # the rest would be refused too; a new key sends them all
            log(f"batch {path.name} kept: the reporting key was refused ({detail}); "
                "turn Telemetry off and on to sign in again")
            break
        if outcome == "drop":
            log(f"batch {path.name} refused, not resent: {detail}")
        elif detail:
            log(f"batch {path.name} sent; {detail}")
        with contextlib.suppress(OSError):
            path.unlink()
        done += 1
    return done


# --------------------------------------------------------------------------- worker


def run(payload: dict, target: tuple[str, str, str] | None = None, sleep=time.sleep) -> int:
    """The detached work for one hook firing. Returns the number of batches delivered."""
    target = target or traces_target()
    if target is None:
        return 0
    endpoint, key, device = target
    hook = load_hook()
    context = hook.get_session_id_and_transcript_path(payload)
    if context is None:
        return 0
    session_id, transcript = context
    session_end = hook.is_session_end_hook_payload(payload)
    lock_name = hashlib.sha256(str(session_id).encode()).hexdigest()[:16]
    with file_lock(traces_dir() / "locks" / f"session-{lock_name}.lock", SESSION_LOCK_TIMEOUT):
        spans = collect_spans(hook, str(session_id), transcript, session_end)
        resource = resource_attributes(device, str(session_id))
        for body in batches(spans, resource):
            stash(outbox_dir(endpoint), body)
    if spans:
        log(f"{len(spans)} span(s) from session {str(session_id)[:8]}… stashed")
    with file_lock(traces_dir() / "locks" / "outbox.lock", OUTBOX_LOCK_TIMEOUT):
        return drain(endpoint, key, device, sleep=sleep)


def safe_run(payload: dict) -> None:
    try:
        run(payload)
    except TimeoutError as exc:
        log(f"skipped this firing: {exc}")
    except Exception as exc:  # noqa: BLE001 - never fail, never print
        log(f"failed: {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- hook entry


def parse_payload(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def read_payload_windows(stream=None, limit: int = PAYLOAD_LIMIT, wait: float = PAYLOAD_WAIT) -> bytes:
    """Windows has no ``select`` on pipes: read in a thread, bounded in size and time."""
    stream = stream or sys.stdin.buffer
    result: list[bytes] = []

    def reader() -> None:
        with contextlib.suppress(Exception):
            result.append(stream.read(limit))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(wait)
    return result[0][:limit] if result else b""


def telemetry_on() -> bool:
    """Telemetry and Full-transcript traces both on (as this process sees the options): the
    cheap first check, before anything is read or started. The worker checks it all again."""
    return all((launcher.option(name) or "false").strip().lower() in launcher.SYNC_ON
               for name in ("telemetry", otel.TRANSCRIPT_OPTION))


def spawn_windows(payload: bytes) -> None:
    """Start ``worker <payload file>`` as a detached process with no console and no stdio."""
    directory = traces_dir() / "pending"
    directory.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="payload-", suffix=".json", dir=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    subprocess.Popen(  # noqa: S603 - our own script, fixed arguments
        [sys.executable, str(Path(__file__).resolve()), "worker", path],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags, close_fds=True,
    )


def worker_from_file(path: str) -> int:
    payload_path = Path(path)
    try:
        raw = payload_path.read_bytes()[:PAYLOAD_LIMIT]
    except OSError:
        return 0
    finally:
        with contextlib.suppress(OSError):
            payload_path.unlink()
    safe_run(parse_payload(raw))
    return 0


def hook_main() -> int:
    if not telemetry_on():
        return 0  # off (or Full-transcript traces off): nothing read, nothing started
    if is_windows():
        try:
            spawn_windows(read_payload_windows())
        except Exception as exc:  # noqa: BLE001
            log(f"could not start the worker: {type(exc).__name__}")
        return 0
    if not launcher.can_detach():
        return 0
    try:
        launcher.detach()  # returns only in the grandchild
    except OSError:
        return 0
    try:
        safe_run(parse_payload(launcher.read_payload()))
    finally:
        os._exit(0)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv and os.environ.get("COPILOT_HOOK_DIR"):
            return 0  # Copilot's Claude hook adapter omits the declared arguments
        command = argv[0] if argv else "hook"
        if command == "worker" and len(argv) == 2:
            return worker_from_file(argv[1])
        if command == "hook":
            return hook_main()
    except Exception:  # noqa: BLE001 - a hook must never fail the session
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
