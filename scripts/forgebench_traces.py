#!/usr/bin/env python3
"""Send each Claude Code turn to Forgebench as Langfuse-shaped trace spans (FB-2166).

Usage (what ``hooks/hooks.json`` runs on ``Stop`` and ``SessionEnd``, exec form)::

    forgebench_traces.py hook

A turn looks in Forgebench exactly as the official Langfuse Claude Code plugin
(langfuse/claude-observability-plugin) shows it: its transcript parser and turn assembly are
vendored in ``_vendor/langfuse_claude_code/`` (prompt, every model call with its input history,
thinking and token usage, every tool call with input and output, subagents, skills, async
agents, levels and timings from the transcript). The Langfuse SDK is replaced by
``forgebench_langfuse_otlp.py``, which produces the same spans, and the spans go to
``<telemetry address>/v1/telemetry/otlp/v1/traces`` as OTLP/JSON with the plugin's reporting key:
the address Claude Code's own exporter uses, which for a workspace with its own deployment is
its data plane (FB-2191), verified with ``forgebench_tls`` (FB-2196). While FB-2191's rules hold
that address (``hold_reason``) nothing is sent, deleted or moved: the firing is skipped.

Consent. Runs only while all of these hold, checked again at every firing: the plugin's
Telemetry and Full-transcript traces (``transcript_traces``, default off) settings are on (a
value saved off in Claude Code's user settings, ``pluginConfigs["forgebench@<marketplace>"].options``
(this edition's own entry only), which is where ``/config`` stores them, wins over this session's environment; see "Settings" below), no organisation-managed
settings configure telemetry, Claude Code's settings carry the plugin's own exporter with trace
capture through this hook (Claude Code's own trace export off), and this running session's
environment matches (prompt logging on, the same endpoint, no native trace export). Never both:
while Claude Code exports traces itself, in the settings or in this session, the hook is silent.

Only turns after consent. A turn is sent only if it started after the last moment the hook
knew consent was missing: the consent watermark in ``claude-traces/<profile>/consent.json``
(timestamps, a ``closed`` flag and a key fingerprint). It moves forward when traces are switched
to this hook (enable, ``traces on``, session start), at every firing that finds the gate closed
(machine-wide, or for one session when only that session's environment says no, also on the hook's cheap path),
and when the reporting key changes (the parser state is then deleted too). A firing that finds the
gate closed for the machine, and a prompt typed while it is (UserPromptSubmit, through
``forgebench_otel.py announce``), set ``closed`` and ``closed_at``. Every synchronous hook path
tries the consent lock for PROMPT_LOCK_TIMEOUT only; when it is busy, the moment is written
beside it (``consent-marks/``, the moment in an empty file's name) and merged by the next holder, so it is never lost or waited for (a closed moment from before the last reopen closes nothing again); the first open check after that (the next prompt or firing) moves the watermark to
the later of ``closed_at`` and the /config save that turned it on (the settings file's mtime when
later than ``closed_at``, else that moment), once, so a turn that started while off is never sent,
even one interrupted without a Stop, and a later unrelated settings write moves nothing. No record yet
(consent given in a way this machine did not see): from when the settings file was last saved.
A stored value that is not a finite number counts as now (fail closed); a watermark or
``closed_at`` ahead of the clock (read under the consent lock) counts as now, so a clock that
stepped back lowers a stored watermark that was set while it ran ahead (turns stamped between the
corrected clock and that value can then be sent); nothing else ever lowers it. Turns that started earlier (the backlog of a running or
resumed session, turns from while it was off, turns Claude Code already exported) are skipped
while the transcript position still advances, so they are never sent later either; a turn whose
prompt has no timestamp is skipped too. A compaction summary counts as starting when the
earliest row before it in the file did, or as unknown (before consent) when that cannot be
known (``compaction_starts``). A summary of earlier content written after the watermark (mid-turn
auto-compaction, ``/compact`` and its reply) is replaced by COMPACT_PLACEHOLDER and the rest of
its turn is sent; one written before it is skipped with its turn. Their messages are also left out of later
turns' generation input history (``ConsentHistory``); ``history_trimmed`` (on the turn's own
generations only) counts them together with the messages dropped for size. A subagent's (or
workflow agent's) own transcript follows the same rule: its turns that started before the
watermark are left out of its spans and its history (``emit_subagent_observations``). This covers what the
hook builds from the transcript: a reply the model wrote after consent may still quote earlier
content.

Who decides. Only a value saved off (``pluginConfigs`` in the user settings), managed settings,
or the settings' exporter (absent, not ours, not hook mode, not https) close the gate for the
machine. An option off only in this process's environment (a session started before it was
saved on) closes this session only: nothing is deleted. Settings that cannot be read right now
(empty, mid-write, not a JSON object) or a missing key skip the firing and change nothing. With
two editions installed side by side, the hook of the edition whose URL the exporter does not use
does nothing (decided before any option is looked at), and the owning edition reads only its own
``pluginConfigs`` entry: the other edition's saved values never close, purge or move anything.

Opt-out removes the data. A firing that finds the gate closed for the machine deletes the outbox,
the transcript parser's state (it holds transcript rows), queued Windows payloads and deferred
session ends; only ``consent.json`` (with ``consent-marks/``), ``profile.json``, lock files and the
log (counts and status only) stay. Each
Claude configuration (user settings path, symlinks resolved; on macOS's case-insensitive disks
two spellings of one folder are two profiles) has its own ``claude-traces/<profile>/`` folder, so
an opt-out in one never touches another's. A folder whose ``profile.json`` names a settings file
that is gone loses everything but its consent record after PROFILE_MAX_AGE unused
(``sweep_profiles``); a folder without one is kept.

Never sent: a user id (the server takes it from the key), images, Langfuse keys, and the
metadata in ``DROPPED_METADATA`` (working directory, project, git branch, transcript paths,
host).

Size: at most MAX_BATCH_SPANS spans and MAX_BATCH_BYTES bytes per request. A generation's input
history over MAX_FIELD_CHARS characters loses its oldest messages (leading system messages and
the newest message stay), so its JSON stays valid; the number dropped is sent as metadata
``history_trimmed`` (with the messages left out for consent, above). If what is left is still too long, its longest strings are cut at a
character boundary and end with ``[... truncated N characters]``, still valid JSON. A span too
large for a request on its own is left out and logged.

Delivery. The hook returns at once. POSIX: a double fork (like ``forgebench_sync_launcher.py``)
so the work survives the hook's process tree being killed; Windows: a detached child process.
The worker takes a per-session lock, reads the transcript from where the last firing stopped
(upstream's state: offset, emitted observations, held async turns), stashes each batch in the
outbox and only then saves that state (a crash in between re-reads the same turns; ids are
deterministic, so the resend is byte-identical). Then it posts the outbox, oldest first. The
outbox belongs to one endpoint and one key (non-reversible fingerprints name it): batches
stashed for this endpoint under another key are deleted, never sent with a different key;
another endpoint's batches are kept (age and size bounds only) and never sent here. Redirects are never
followed (a 3xx is a failure: the key never goes to another address). A batch counts as sent
only on a 2xx with an OTLP acknowledgment. Network errors leave everything for a later firing.
5xx, 429, 3xx, 404, 405, 408, 425 and a 2xx without a valid acknowledgment back that batch off
(``Retry-After`` honoured) while later batches go on. Such an answer counts as an attempt
against the batch only when another batch was sent in the same drain; after MAX_ATTEMPTS it is
dropped and logged. When nothing gets through (PROBE_FAILURES such answers in a row: an outage),
the drain stops and nothing counts: the batches stay up to the age bound. 401 keeps the batches (the key may be valid again). Other 4xx drop the batch. The outbox
is bounded by age, count and bytes. A SessionEnd that cannot get the session's lock is kept and
replayed by a later firing, so held async turns are still flushed. Nothing is printed and the
exit status is always 0.

Files (under ``~/.forgebench-session-reviewer/claude-traces/<profile>/``, directories 0700,
files 0600): ``outbox/<endpoint>/<endpoint and key>/``, ``state/`` (the parser's state and nothing else), ``consent.json``, ``consent-marks/`` (moments
recorded while the consent lock was busy, merged into ``consent.json``), ``profile.json``, ``locks/`` (swept after 30 days unused), ``pending/`` (Windows), ``deferred-ends/`` and
``forgebench_traces.log`` (counts, outcomes and HTTP status only: no span names, paths, session
ids, keys or content).

Settings: Claude Code saves the plugin's options from ``/config`` (and the install dialog) in
the user settings file under ``pluginConfigs["<plugin>@<marketplace>"].options`` and passes them
to hooks as ``CLAUDE_PLUGIN_OPTION_<NAME>`` environment variables with the value they had when
the session started. This hook re-reads the saved value at every firing: saving an option off
stops the hook at the next firing, mid-session. Saving Full-transcript traces on for the first
time does not start the hook before the next session start (that session started with Claude
Code's own trace export, which it keeps). In a session that started in hook mode, off and on
again through /config resumes at the next firing; the watermark keeps the turns from while it
was off out (see above). If the vendored parser cannot use its state folder it would fall back
to ``~/.claude/state`` (the official Langfuse plugin's folder): the firing is skipped instead.

Windows: the hook entry is the same as the plugin's other hooks (``${CLAUDE_PLUGIN_ROOT}/scripts/
<script>.py`` run directly, which needs Python registered for ``.py`` files); the detached
worker, the ``msvcrt`` lock and the machine-wide state lock are covered by tests with mocks only,
not on a Windows machine.

Python 3.10+, stdlib only.
"""

from __future__ import annotations

import contextlib
import dataclasses
import email.utils
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

HERE = Path(__file__).absolute().parent  # keep Claude Code's installation path through sibling imports
sys.path.insert(0, str(HERE))
import forgebench_langfuse_otlp as otlp  # noqa: E402  (same directory)
import forgebench_otel as otel  # noqa: E402  (settings, key, device id, state dir)
import forgebench_tls  # noqa: E402  (same directory; FB-2196)

launcher = otel.launcher
VENDORED_HOOK = HERE / "_vendor" / "langfuse_claude_code" / "langfuse_hook.py"

TRACES_SUFFIX = "/v1/traces"  # appended to the OTLP base Claude Code's own export uses
SOURCE_ATTR, SOURCE = "forgebench.source", "claude-code-hook"
DEVICE_ATTR, DEVICE_HEADER = "forgebench.device.id", "x-forgebench-device-id"
SOURCE_HEADER = "x-forgebench-source"  # lets the receiver apply the hook's body cap while reading
USER_AGENT = "forgebench-plugin-traces"
MAX_BATCH_SPANS = 500  # the receiver takes at most 500 hook spans per request
MAX_BATCH_BYTES = 4 * 1024 * 1024  # uncompressed; the receiver caps hook requests at 8 MiB
# Per field, in characters (as the receiver counts them). A generation's input history over it
# loses its oldest messages here, by the same rule as the receiver, so the JSON stays valid.
MAX_FIELD_CHARS = 64_000
TRUNCATED_MARK = " [... truncated {n} characters]"
INPUT_ATTR = "langfuse.observation.input"
TYPE_ATTR = "langfuse.observation.type"
METADATA_PREFIX = "langfuse.observation.metadata."
TRIMMED_ATTR = METADATA_PREFIX + "history_trimmed"
# Metadata never sent (the receiver drops the same keys): local paths, host and identity.
DROPPED_METADATA = frozenset({
    "cwd", "project", "git_branch", "transcript_path", "subagent_transcript_path",
    "session_id", "parent_trace_id", "parent_span_id", "hostname", "host", "user_id", "user_email",
})
POST_TIMEOUT = 10.0  # seconds, plus 1 s per POST_TIMEOUT_CHUNK bytes of body
POST_TIMEOUT_CHUNK = 128 * 1024
NATIVE_PROCESS_KEYS = ("OTEL_TRACES_EXPORTER", "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA")
BACKOFF = (0.5, 2.0)  # waits before the 2nd and 3rd try within one firing
MAX_INLINE_WAIT = 5.0  # a longer Retry-After is honoured across firings instead
MAX_RETRY_AFTER = 3600.0
RETRY_STATUSES = frozenset({301, 302, 303, 307, 308, 404, 405, 408, 425, 429})  # and every 5xx
THROTTLED = frozenset({429, 503})  # the server is busy: stop this drain, later batches would wait too
MAX_ATTEMPTS = 8  # retryable answers for one batch while others were sent, then it is dropped
ATTEMPT_BACKOFF = 60.0  # seconds, doubled per failure, at most MAX_RETRY_AFTER
PROBE_FAILURES = 2  # retryable answers in a row with nothing sent: the server is down, stop
SESSION_LOCK_TIMEOUT = 60.0
SESSION_END_LOCK_TIMEOUT = 300.0
DEFERRED_LOCK_TIMEOUT = 2.0
OUTBOX_LOCK_TIMEOUT = 60.0
OUTBOX_MAX_FILES = 500
OUTBOX_MAX_BYTES = 64 * 1024 * 1024
OUTBOX_MAX_AGE = 7 * 24 * 3600
PENDING_MAX_AGE = 600
PENDING_MAX_FILES = 50
LOCK_MAX_AGE = 30 * 24 * 3600
PAYLOAD_LIMIT = launcher.PAYLOAD_LIMIT
PAYLOAD_WAIT = launcher.PAYLOAD_WAIT
OPEN, SESSION, MACHINE, FOREIGN, UNKNOWN = "open", "session", "machine", "foreign", "unknown"  # gate results
HELD = "traces held: where this workspace's data goes is unknown or not the exporter's address; nothing changed"
PURGED = ("outbox", "state", "pending", "deferred-ends")  # what opt-out deletes
PROFILE_FILE = "profile.json"
PROFILE_MAX_AGE = 30 * 24 * 3600  # a configuration whose settings file is gone: its folder goes
CONSENT_LOCK_TIMEOUT = 10.0  # the detached worker only
# Every synchronous hook path (UserPromptSubmit, the Stop/SessionEnd cheap path, the settings
# hook): the consent lock is tried this long only. Busy, a closed moment or a watermark move is
# written beside it (``consent-marks/``) and merged by the next holder: never lost, never waited for.
PROMPT_LOCK_TIMEOUT = 0.5
MARKS = "consent-marks"

_log: logging.Logger | None = None


# --------------------------------------------------------------------------- paths and logging


def settings_key(settings: Path | None = None) -> str:
    """The user settings file of one Claude Code configuration, spelled one way: symlinks
    resolved and, on Windows, case folded (``CLAUDE_CONFIG_DIR`` reached two ways is one profile).
    Not case folded on macOS: on a case-insensitive disk, two spellings of one folder are two
    profiles (each purges its own folder when it fires and finds the option saved off)."""
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(settings or otel.settings_path()))))


def profile_tag(settings: Path | None = None) -> str:
    """Names one Claude Code configuration (its user settings file: ``CLAUDE_CONFIG_DIR``)."""
    return hashlib.sha256(f"forgebench-profile\0{settings_key(settings)}".encode()).hexdigest()[:16]


def traces_root() -> Path:
    return otel.state_dir() / "claude-traces"


def traces_dir() -> Path:
    """This Claude Code configuration's own folder: an opt-out in one configuration never touches
    another's consent, parser state or outbox."""
    return traces_root() / profile_tag()


def note_profile() -> None:
    """``profile.json`` in this configuration's folder names its settings file (so a folder
    whose configuration is gone can be recognised) and its mtime is the last firing."""
    path = traces_dir() / PROFILE_FILE
    record = {"settings": settings_key()}
    try:
        if json.loads(path.read_text(encoding="utf-8")) == record:
            os.utime(path)
            return
    except (OSError, ValueError):
        pass
    with contextlib.suppress(OSError):
        otel.write_json(path, record)


PROFILE_KEPT = frozenset({"consent.json", PROFILE_FILE, MARKS})  # what the sweep never deletes


def sweep_profiles(now: float | None = None) -> None:
    """Folders of other configurations whose settings file is known to be gone (``profile.json``
    names it and it does not exist: a deleted ``CLAUDE_CONFIG_DIR``, or a volume not mounted
    right now), unused for PROFILE_MAX_AGE, lose their batches, parser state and locks: nothing
    may fire there again to send or purge them. Their consent record stays (``PROFILE_KEPT``), so
    a configuration that comes back keeps its watermark and closed flag. A folder without a
    readable ``profile.json`` (its settings path unknown) is kept as it is."""
    now = time.time() if now is None else now
    mine = traces_dir().name
    try:
        folders = [p for p in traces_root().iterdir()
                   if p.is_dir() and not p.is_symlink() and p.name != mine and len(p.name) == 16
                   and all(c in "0123456789abcdef" for c in p.name)]
    except OSError:
        return
    for folder in folders:
        marker = folder / PROFILE_FILE
        try:
            settings = json.loads(marker.read_text(encoding="utf-8")).get("settings")
            used = marker.stat().st_mtime
        except (OSError, ValueError, AttributeError):
            continue  # its settings path is unknown: kept
        if not isinstance(settings, str) or not settings or os.path.exists(settings):
            continue
        if now - used <= PROFILE_MAX_AGE:
            continue
        removed = False
        with contextlib.suppress(OSError):
            for child in folder.iterdir():
                if child.name in PROFILE_KEPT:
                    continue
                removed = True
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    with contextlib.suppress(OSError):
                        child.unlink()
        if removed:
            log("the data of a configuration whose settings file is gone was deleted (its consent record kept)")


def endpoint_fingerprint(endpoint: str) -> str:
    return hashlib.sha256(f"forgebench-endpoint\0{endpoint}".encode()).hexdigest()[:16]


def key_fingerprint(endpoint: str, key: str) -> str:
    """Names the outbox of one endpoint and one key; the key cannot be recovered from it."""
    return hashlib.sha256(f"forgebench-outbox\0{endpoint}\0{key}".encode()).hexdigest()[:24]


def outbox_dir(endpoint: str, key: str) -> Path:
    """One stash per endpoint and key: a batch is only ever sent where, and as whom, it was meant."""
    return traces_dir() / "outbox" / endpoint_fingerprint(endpoint) / key_fingerprint(endpoint, key)


def private_dir(path: Path) -> Path:
    """``path`` as a 0700 directory; parents it has to create are 0700 too, whatever the umask."""
    created = []
    parent = path
    while not parent.exists() and parent.parent != parent:
        created.append(parent)
        parent = parent.parent
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in (path, *created):
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
    return path


def log(message: str) -> None:
    """Append to ``claude-traces/forgebench_traces.log`` (rotated, 0600). Counts, outcomes and
    HTTP status only: never a key, span name, path, session id or content."""
    global _log
    try:
        if _log is None:
            private_dir(traces_dir())
            path = traces_dir() / "forgebench_traces.log"
            logger = logging.getLogger("forgebench_traces")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
            handler = RotatingFileHandler(str(path), maxBytes=1_000_000, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger.addHandler(handler)
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
            _log = logger
        _log.info(message)
    except Exception:  # noqa: BLE001 - logging must never fail the hook
        pass


# --------------------------------------------------------------------------- gate


ON, SAVED_OFF, STALE_OFF = "on", "saved-off", "stale-off"  # option states


def option_state(name: str, settings: dict) -> str:
    """A Boolean plugin option of this edition as of now, read from its own entry
    (``pluginConfigs["forgebench@<the marketplace it was installed from>"]``,
    ``otel.own_option_flag``; with no value there, a saved off in any entry that is not a known
    other edition's): another edition's saved values never close, purge or move anything here.
    SAVED_OFF: saved off (that wins: the user's choice as of now). Else this process's
    ``CLAUDE_PLUGIN_OPTION_<NAME>`` (its value when the session started), else a saved on, else
    the edition default: ON, or STALE_OFF (no saved "off" says so; only this process's
    environment or the default)."""
    saved = otel.own_option_flag(settings, name)
    if saved is False:
        return SAVED_OFF
    value = os.environ.get(f"CLAUDE_PLUGIN_OPTION_{name.upper()}", "")
    if not launcher.is_unset(value):
        return ON if otel.switch_word_on(value) else STALE_OFF  # as the repository drop reads it
    if saved is True:
        return ON
    return ON if otel.switch_word_on(launcher.manifest_default(name) or "false") else STALE_OFF


def option_on(name: str, settings: dict) -> bool:
    return option_state(name, settings) == ON


def read_settings() -> dict | None:
    """Claude Code's user settings as of now; ``{}`` when the file does not exist. None when it
    cannot be read as a JSON object right now (unreadable, empty, mid-write by another tool, not
    an object): "unknown", which is never taken as an opt-out."""
    path = otel.settings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not text.strip():
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def exporters(value: Any) -> set[str]:
    """``OTEL_TRACES_EXPORTER`` is a comma-separated list (e.g. ``console,otlp``)."""
    return {part.strip().lower() for part in str(value or "").split(",") if part.strip()}


def native_traces_in_session(environ: dict | None = None) -> bool:
    """Claude Code applies its settings' ``env`` when a session starts and hooks inherit it: a
    session started before the switch to Full-transcript traces still exports traces itself."""
    environ = os.environ if environ is None else environ
    return ("otlp" in exporters(environ.get("OTEL_TRACES_EXPORTER"))
            or environ.get("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "").strip() == "1")


def session_allows(env: dict, environ: dict | None = None) -> bool:
    """This running session (whose environment includes managed settings) logs prompts and
    exports to the same Forgebench endpoint as the settings say."""
    environ = os.environ if environ is None else environ
    if environ.get("OTEL_LOG_USER_PROMPTS", "").strip() != "1":
        return False
    return environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/") == env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")


def own_exporter(env: dict, settings: dict | None = None) -> bool:
    """The settings' exporter points at this edition's Forgebench (prod and dev editions install
    side by side and both hooks fire): only the owning edition's hook acts on it. A workspace
    with its own deployment (FB-2191) exports to its data plane, so the exporter's control plane
    (``otel.export_control``: recorded at setup, the CLI's profile or the administrator's pin) is
    compared too; this edition's URL is the pinned control plane when only the default is set
    (``launcher.with_pinned_control``)."""
    if settings is not None and otel.our_helper(settings):
        try:
            if not otel.exporter_helper_matches(settings):
                return False
        except otel.Refused:
            return False
    configured = launcher.with_pinned_control(otel.configured_url() or "")
    own = launcher.sync_url(configured, os.environ.get(launcher.MCP_URL_ENV, ""))
    endpoint = str(env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").rstrip("/").removesuffix(otel.OTEL_SUFFIX)
    if not own:
        return False
    if own == launcher.sync_url(endpoint):
        return True
    if settings is None:
        return False
    try:
        control = otel.export_control(settings)
    except Exception:  # noqa: BLE001 - unknown: not ours, so this hook does nothing
        return False
    return otel.rules.same(own, launcher.sync_url(control))


def foreign_exporter(settings: dict) -> bool:
    """The settings' exporter is a Forgebench one of another edition (prod and dev installed side
    by side): decided first, so a non-owning edition's options (saved off, or off in its
    environment) never delete or move anything of the owner's."""
    env = otel.env_of(settings)
    return otel.exporter_status(env) == "ours" and not own_exporter(env, settings) and not owner_unknown(settings)


def owner_unknown(settings: dict) -> bool:
    """Whose exporter it is can't be told: a static exporter (no headers helper of ours, so no
    recorded control plane) while the CLI's saved profile, which would name its control plane,
    can't be read. Samar Verma (FB-2191, 2026-12-24): when its address ends in ForgeBench's
    telemetry path this is a hold (``owner_held``), not "foreign"; other addresses are unchanged."""
    if otel.our_helper(settings):
        return False
    try:
        otel.rules.profiles()
    except otel.rules.Held:
        return True
    return False


def owner_held(settings: dict) -> bool:
    """True when ``owner_unknown`` holds the exporter at ForgeBench's telemetry path: the held line
    is written (through ``hold_reason``), nothing is sent or deleted and no watermark moves."""
    env = otel.env_of(settings)
    if otel.exporter_status(env) != "ours" or own_exporter(env, settings) or not owner_unknown(settings):
        return False
    with private_umask():
        if hold_reason(settings):  # the message may name an address: never logged
            log(HELD)
        else:
            log("traces held: whose exporter this is can't be told; nothing changed")
    return True


def hold_reason(settings: dict) -> str | None:
    """Why nothing may be sent now although consent is given (FB-2191's holds, read through its
    own helpers, never decided here): the address the workspace's data goes to is unknown,
    unconfirmed or not the exporter's (``rules.refusal``, ``rules.hold_reason`` as the headers
    helper applies it, ``otel.exporter_moved``), the administrator's pin disagrees, a settings
    file or the CLI's profile can't be read, or a repository's settings named an address or the
    state directory. A hold is temporary: nothing is deleted and no watermark moves."""
    try:
        control = otel.export_control(settings)
        entry, _ = otel.installation(settings)
        config = otel.read_json(otel.state_dir() / otel.HELPER_CONFIG) if otel.our_helper(settings) else {}
        return otel.rules.hold_reason(settings, control, entry, config.get("endpoint"))
    except Exception as exc:  # noqa: BLE001 - unknown is a hold, never a send
        return f"the destination could not be checked ({type(exc).__name__})"


def gate(environ: dict | None = None, settings: dict | None = None) -> tuple[tuple[str, str, str] | None, str]:
    """``((endpoint, key, device_id), OPEN)`` when this session may send traces now. Else why not:

    - MACHINE: the saved settings or managed settings say off (an option saved off, managed
      telemetry, no exporter of ours in hook mode, an endpoint we never send to). Nothing on this
      Claude configuration may send: the caller moves the watermark and deletes stored data.
    - SESSION: only this running session says no (its environment from session start: an option
      off only there, other telemetry settings). This session sends nothing; nothing is deleted.
    - FOREIGN: the exporter belongs to another edition of the plugin: this hook does nothing
      (checked before anything else). When whose it is can't be told (``owner_held``), the
      firing is held instead: UNKNOWN, with the held line logged. Either way, an option saved off
      in this edition's own entry is recorded for this edition only (``note_unowned_off``).
    - UNKNOWN: the settings cannot be read right now, or there is no key: skip this firing only.
    """
    settings = read_settings() if settings is None else settings
    if settings is None:
        log("traces skipped: the settings file cannot be read right now; nothing changed")
        return None, UNKNOWN
    try:
        otel.installation(settings)
    except otel.Refused:
        log(HELD)
        return None, UNKNOWN
    if foreign_exporter(settings):
        note_unowned_off(settings)
        return None, FOREIGN
    if owner_held(settings):
        note_unowned_off(settings)
        return None, UNKNOWN
    states = (option_state("telemetry", settings), option_state(otel.TRANSCRIPT_OPTION, settings))
    if SAVED_OFF in states:
        return None, MACHINE
    if otel.managed_telemetry():
        log("traces skipped: managed settings configure telemetry")
        return None, MACHINE
    env = otel.env_of(settings)
    if otel.exporter_status(env) != "ours" or not otel.hook_traces(env):
        return None, MACHINE  # off, or Claude Code exports traces itself: never send a turn twice
    if STALE_OFF in states:
        return None, SESSION  # off only in this session's environment (it started before the switch)
    if native_traces_in_session(environ) or not session_allows(env, environ):
        return None, SESSION  # this session started with other telemetry settings
    base = env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")
    url = launcher.sync_url(base.removesuffix(otel.OTEL_SUFFIX))
    if not url:
        log("traces skipped: the telemetry endpoint is not https (or loopback http)")
        return None, MACHINE
    if hold_reason(settings):  # the message may name an address: never logged
        log(HELD)
        return None, UNKNOWN
    key = otel.current_key(settings)
    if not key:
        log("traces skipped: no reporting key on this machine (turn Telemetry off and on to sign in again)")
        return None, UNKNOWN
    return (url + otel.OTEL_SUFFIX + TRACES_SUFFIX, key, otel.device_id()), OPEN


def traces_target() -> tuple[str, str, str] | None:
    """``(endpoint, key, device_id)`` when this session may send traces now, else None."""
    return gate()[0]


# --------------------------------------------------------------------------- consent watermark


def consent_path() -> Path:
    return traces_dir() / "consent.json"


def _session_tag(session_id: str) -> str:
    return hashlib.sha256(f"forgebench-session\0{session_id}".encode()).hexdigest()[:16]


def _read_consent() -> dict:
    """``consent.json``; ``{}`` when there is none. A record that cannot be read as an object
    counts as a watermark that is not a number (now: fail closed)."""
    try:
        value = json.loads(consent_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"not_before": "unreadable"}
    return value if isinstance(value, dict) else {"not_before": "unreadable"}


def _finite(value: Any) -> float | None:
    """A finite number, else None (NaN, infinity, Booleans, text that is not a number)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _number(value: Any) -> float:
    number = _finite(value)
    return 0.0 if number is None else number


def _mark(value: Any, clock: float, missing: float) -> tuple[float, bool]:
    """A stored watermark made safe: ``missing`` when absent, ``clock`` when it is not a finite
    number (fail closed: never "send everything"), and ``clock`` when it lies ahead of it (a
    clock that was ahead must not hold turns back). ``clock`` is the real time read under the
    consent lock, never a caller's earlier ``now``: a value another holder stored while this
    caller waited is not "in the future" and is kept. Only a clock that stepped back lowers a
    watermark here (ahead of the clock counts as now). Second value: whether it had to be
    repaired."""
    if value is None:
        return missing, True
    number = _finite(value)
    if number is None or number > clock:
        return clock, True
    return number, False


def settings_saved_at(now: float) -> float:
    """When the user settings were last written (where /config saves the options and enable the
    exporter), at most ``now``; ``now`` when unknown. Consent recorded there is no older."""
    try:
        return min(otel.settings_path().stat().st_mtime, now)
    except (OSError, ValueError, OverflowError):
        return now


def _sessions(data: dict) -> dict:
    return data.get("sessions") if isinstance(data.get("sessions"), dict) else {}


def marks_dir() -> Path:
    return traces_dir() / MARKS


# A side record is an empty file whose name holds the moment: ``<ns>-<c|o|e>-<session or edition tag|m>-<rand>.json``
# (``c``: the gate was found closed; ``m``: machine-wide; ``e``: an edition's own off,
# ``note_unowned_off``), so merging one never opens it.
MARK_NAME = re.compile(r"^(\d{1,20})-([coe])-([0-9a-f]{16}|m)-[0-9a-f]{8}\.json\Z", re.ASCII)
MARKS_PER_HOLDER = 200  # a synchronous holder removes at most this many (merged again: idempotent)
MARK_JUNK_AGE = 300  # anything else in ``consent-marks/`` (set aside, not ours) goes after this


def write_mark(at: float, session_tag: str | None = None, closed: bool = False, edition: bool = False) -> None:
    """The consent lock was busy on a synchronous hook path: the moment (a watermark move, and
    whether the gate was found closed) is written as its own empty file, created atomically
    under its final name and without the lock, and merged into ``consent.json`` by the next
    holder of the lock (``consent_record``). ``edition``: ``session_tag`` is an edition's tag and
    the moment its own option was found saved off (``note_unowned_off``)."""
    directory = private_dir(marks_dir())
    moment = _finite(at)
    moment = time.time() if moment is None else min(max(moment, 0.0), 1e10)
    tag = session_tag if session_tag and re.fullmatch(r"[0-9a-f]{16}", session_tag) else "m"
    if edition and tag == "m":
        return  # never: an edition's record always has its tag
    kind = "e" if edition else "c" if closed else "o"
    name = f"{int(moment * 1e9):020d}-{kind}-{tag}-{uuid.uuid4().hex[:8]}.json"
    os.close(os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600))
    log("consent lock busy: the moment was recorded beside it, merged later")


def _set_aside(path: Path) -> None:
    """A mark that cannot be removed (or an entry that only looks like one) is renamed so it is
    never merged again; swept after MARK_JUNK_AGE."""
    with contextlib.suppress(OSError):
        os.replace(path, path.with_name(f".bad-{uuid.uuid4().hex[:8]}-{path.name}"))


def _sweep_mark_junk(entry: os.DirEntry, clock: float) -> None:
    with contextlib.suppress(OSError):
        if clock - entry.stat(follow_symlinks=False).st_mtime <= MARK_JUNK_AGE:
            return
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
        else:
            os.unlink(entry.path)


def _merge_marks(data: dict, clock: float) -> list[Path]:
    """Apply the side records (``write_mark``) to ``data``, oldest first, from their names only;
    returns their files, oldest first (removed once ``data`` is saved). An entry with a mark's
    name that is not a regular file is set aside, never applied (it cannot be ours, and must not
    close the gate at every firing); anything else older than MARK_JUNK_AGE is deleted."""
    try:
        with os.scandir(marks_dir()) as listing:
            entries = list(listing)
    except OSError:
        return []
    marks = []
    for entry in entries:
        match = MARK_NAME.match(entry.name)
        try:
            regular = entry.is_file(follow_symlinks=False)
        except OSError:
            regular = False
        if match and regular:
            marks.append((int(match[1]), entry.name, match))
        elif match:
            _set_aside(Path(entry.path))
        else:
            _sweep_mark_junk(entry, clock)
    marks.sort()
    for at_ns, _, match in marks:
        if match[2] == "e":
            if match[3] != "m":
                _note_edition_off(data, match[3], at_ns / 1e9, clock)
            continue
        _apply_bump(data, at_ns / 1e9, None if match[3] == "m" else match[3], match[2] == "c", clock)
    if any(match[3] != "m" and match[2] != "e" for _, _, match in marks):
        _prune_sessions(data, clock)
    return [marks_dir() / name for _, name, _ in marks]


@contextlib.contextmanager
def consent_record(timeout: float = CONSENT_LOCK_TIMEOUT) -> Iterator[dict]:
    """``consent.json`` under its lock, with the side records of busy moments merged in
    (``write_mark``); written back if anything changed. A synchronous holder (``timeout`` at most
    PROMPT_LOCK_TIMEOUT) removes at most MARKS_PER_HOLDER of them; the rest are merged again by
    the next holder (the same result). TimeoutError when the lock is not acquired within
    ``timeout`` seconds."""
    private_dir(traces_dir())
    with file_lock(traces_dir() / "locks" / "consent.lock", timeout):
        data = _read_consent()
        before = json.dumps(data, sort_keys=True)
        merged = _merge_marks(data, time.time())
        yield data
        if json.dumps(data, sort_keys=True) != before:
            otel.write_json(consent_path(), data)
        for path in merged[:MARKS_PER_HOLDER] if timeout <= PROMPT_LOCK_TIMEOUT else merged:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                _set_aside(path)


def _set_closed(data: dict, at: float, clock: float) -> None:
    """The gate was found closed for the machine at ``at`` (kept: the latest such moment; a
    stored one ahead of ``clock``, from a clock that was ahead, gives way to ``clock``). A closed
    moment no later than the last reopen (``reopened_at``: the gate was found open after it,
    e.g. a side record merged late, or a firing that waited for the lock) is already superseded:
    it closes nothing again, it only keeps the watermark at or after it (at the reopen, if that
    dated consent earlier: fail closed). A ``reopened_at`` ahead of ``clock`` (the clock stepped
    back after the reopen) says nothing and supersedes nothing (fail closed)."""
    at = min(at, clock)
    reopened = _finite(data.get("reopened_at"))
    if reopened is not None and reopened > clock:
        reopened = None
    if not data.get("closed") and reopened is not None and at <= reopened:
        current, _ = _mark(data.get("not_before"), clock, 0.0)
        if current < at:
            data["not_before"] = max(at, reopened)
        return
    data["closed"] = True
    previous = _finite(data.get("closed_at"))
    data["closed_at"] = at if previous is None else max(min(previous, clock), at)


def _reopen(data: dict, clock: float) -> float:
    """The first open check after a closed one (``closed`` set): consent dates from the later of
    the last moment the gate was found closed (``closed_at``) and the moment the settings were
    saved on. The settings file's mtime is that moment only if it is later than ``closed_at``
    (a save after the closed check); a file restored with an older time (``cp -p``, a dotfile
    sync) says nothing, and then it is now. Recorded once, so later unrelated writes to the
    settings (``/model``, a permission rule) never move it. Clears the flag and records the
    reopen (``reopened_at``)."""
    data.pop("closed", None)
    closed_at = _finite(data.pop("closed_at", None))
    closed_at = 0.0 if closed_at is None else min(closed_at, clock)  # a clock that was ahead: now
    saved = settings_saved_at(clock)
    on_at = saved if saved > closed_at else clock
    data["reopened_at"] = clock
    return max(closed_at, on_at)


def _apply_bump(data: dict, at: float, session_tag: str | None, closed: bool, clock: float) -> float:
    """Consent was missing at ``at``: the watermark (machine-wide, or the session's) becomes the
    later of its stored value and ``at``; never lower. Both are clamped to ``clock`` only (a
    value ahead of the clock counts as now)."""
    at = min(at, clock)
    if session_tag is None:
        if closed:
            _set_closed(data, at, clock)  # first: it compares the stored watermark with ``at``
        current, _ = _mark(data.get("not_before"), clock, 0.0)
        data["not_before"] = max(current, at)
        return data["not_before"]
    sessions = _sessions(data)
    current, _ = _mark(sessions.get(session_tag), clock, 0.0)
    sessions[session_tag] = value = max(current, at)
    data["sessions"] = sessions
    return value


def _prune_sessions(data: dict, clock: float) -> None:
    """Session watermarks older than LOCK_MAX_AGE go (their sessions are long over). Once per
    write, after every bump is applied, never per side record."""
    data["sessions"] = {k: v for k, v in _sessions(data).items() if _number(v) > clock - LOCK_MAX_AGE}


EDITIONS = "editions"  # in consent.json: per edition tag, the last moment its own option was found saved off


def edition_tag() -> str:
    """Names this edition (``otel.own_plugin_entry``) in ``consent.json``: prod and dev share one
    configuration's folder."""
    return hashlib.sha256(f"forgebench-edition\0{otel.own_plugin_entry()}".encode()).hexdigest()[:16]


def _note_edition_off(data: dict, tag: str, at: float, clock: float) -> None:
    """``tag``'s own option was found saved off at ``at`` (kept: the latest such moment, at most
    ``clock``). The machine record is not touched: the exporter may be another edition's."""
    editions = data.get(EDITIONS) if isinstance(data.get(EDITIONS), dict) else {}
    at = min(at, clock)
    previous = _finite(editions.get(tag))
    editions[tag] = at if previous is None else max(min(previous, clock), at)
    data[EDITIONS] = editions


def _fold_edition_off(data: dict, clock: float) -> None:
    """An open check of this edition: an off of its own recorded while it could not act
    (``note_unowned_off``) closes the machine record at that moment, so the reopen that follows
    dates consent from the save on (``_reopen``). It is this edition's exporter now, so its own
    record applies to the machine. A value that is not a number counts as now (fail closed)."""
    editions, tag = data.get(EDITIONS), edition_tag()
    if not isinstance(editions, dict) or tag not in editions:
        return
    at = _finite(editions.pop(tag))
    if not editions:
        data.pop(EDITIONS, None)
    _set_closed(data, clock if at is None else min(at, clock), clock)


def note_unowned_off(settings: dict, now: float | None = None) -> None:
    """The gate stopped before its saved-off check: the exporter is another edition's
    (FOREIGN) or whose it is can't be told (``owner_held``). Nothing of the machine's is moved
    or deleted then, but an option saved off in this edition's own entry is still the user's
    choice for this edition: its moment is recorded under this edition's tag only, and folded
    into the machine record at this edition's next open check (``_fold_edition_off``). Without
    it, a turn typed while saved off would be sent once the exporter is this edition's again
    and the option saved on (review F2). On a machine that never ran the trace hook nothing is
    written. Synchronous hook paths: the lock is tried briefly; busy, a side record is written.
    Never raises (it runs in the synchronous hook): a failure is logged."""
    if not traces_dir().exists():
        return
    states = (option_state("telemetry", settings), option_state(otel.TRANSCRIPT_OPTION, settings))
    if SAVED_OFF not in states:
        return
    now = time.time() if now is None else now
    try:
        with private_umask():
            tag = edition_tag()
            try:
                with consent_record(PROMPT_LOCK_TIMEOUT) as data:
                    _note_edition_off(data, tag, now, time.time())
            except TimeoutError:
                write_mark(now, tag, edition=True)
    except Exception as exc:  # noqa: BLE001 - a hook never fails
        log(f"could not record the saved off: {type(exc).__name__}")


def bump_watermark(session_id: str | None = None, now: float | None = None, closed: bool = False,
                   timeout: float = PROMPT_LOCK_TIMEOUT) -> float:
    """Record that consent was missing at ``now`` (machine-wide, or for one session). Turns
    that started earlier are never sent. ``closed``: the gate was found closed for the machine;
    the first open check after it moves the watermark to when the settings were saved on
    (``_reopen``). Returns the new value. Runs on synchronous hook paths: the lock is tried for
    ``timeout`` only; busy, the moment is written beside it (``write_mark``), never dropped."""
    now = time.time() if now is None else now
    tag = None if session_id is None else _session_tag(session_id)
    try:
        with consent_record(timeout) as data:
            clock = time.time()
            value = _apply_bump(data, now, tag, closed, clock)
            if tag is not None:
                _prune_sessions(data, clock)
            return value
    except TimeoutError:
        write_mark(now, tag, closed)
        return now


def note_turn_start(now: float | None = None) -> None:
    """The UserPromptSubmit check (``forgebench_otel.py announce``), on a Claude configuration
    that ran the trace hook before. Gate closed for the machine now (an option saved off,
    managed settings, exporter not in hook mode): ``closed`` is set, so this turn is not sent
    if traces are saved on before its Stop, or if it never gets one (interrupted). Gate open
    again after a closed check: consent is dated now, from the settings' save (``_reopen``),
    before a later unrelated settings write can move the file's mtime. The consent lock is only
    tried briefly (PROMPT_LOCK_TIMEOUT): busy, a closed check is written beside it (``write_mark``,
    merged by the next holder: never lost), and the reopen is left to the next check."""
    if not traces_dir().exists():
        return
    settings = read_settings()
    if settings is None:
        return
    _, scope = gate(settings=settings)
    if scope not in (MACHINE, OPEN):
        return
    now = time.time() if now is None else now
    try:
        with consent_record(PROMPT_LOCK_TIMEOUT) as data:
            clock = time.time()
            if scope == MACHINE:
                _set_closed(data, now, clock)
            else:
                _fold_edition_off(data, clock)
                if data.get("closed"):
                    machine, _ = _mark(data.get("not_before"), clock, 0.0)
                    data["not_before"] = max(machine, _reopen(data, clock))
    except TimeoutError:
        if scope == MACHINE:
            write_mark(now, None, closed=True)


def watermark(session_id: str) -> float:
    """Turns of ``session_id`` that started before this time are never sent (an open firing).

    No record yet (consent given in a way this machine did not see): from when the settings were
    last saved (consent is no older than that). After a firing or a prompt that found the gate
    closed (``closed``): from when the settings were saved on again, so a turn that started while
    off is not sent, even one interrupted without a Stop (``_reopen``). A stored value that is not
    a number, or one ahead of the clock (read under the lock), counts as now."""
    with consent_record() as data:
        clock = time.time()
        machine, repaired = _mark(data.get("not_before"), clock, settings_saved_at(clock))
        _fold_edition_off(data, clock)
        if data.get("closed"):
            machine, repaired = max(machine, _reopen(data, clock)), True
        if repaired:
            data["not_before"] = machine
        sessions = _sessions(data)
        tag = _session_tag(session_id)
        session, repaired = _mark(sessions.get(tag), clock, 0.0) if tag in sessions else (0.0, False)
        if repaired:
            sessions[tag] = session
            data["sessions"] = sessions
    return max(machine, session)


def switch_account(endpoint: str, key: str, now: float | None = None) -> bool:
    """The reporting key (or endpoint) changed since the last open firing, e.g. ``enable`` again
    as another account while hook mode stayed on: from now on only, and the parser state (it
    holds the other account's transcript rows and held turns) is deleted, so nothing of one
    account is sent under another's key. Stores only a non-reversible fingerprint. True if
    switched."""
    now = time.time() if now is None else now
    fingerprint = key_fingerprint(endpoint, key)
    with consent_record() as data:
        previous = data.get("account")
        if previous == fingerprint:
            return False
        data["account"] = fingerprint
        if previous is None:
            return False
        clock = time.time()
        current, _ = _mark(data.get("not_before"), clock, 0.0)
        data["not_before"] = max(current, min(now, clock))
        data.pop("sessions", None)
    for name in ("state", "deferred-ends"):
        shutil.rmtree(traces_dir() / name, ignore_errors=True)
    log("reporting key changed: earlier turns are not sent, transcript state deleted")
    return True


def purge() -> bool:
    """Delete everything that holds transcript content or batches. True if anything was there."""
    found = False
    for name in PURGED:
        path = traces_dir() / name
        if path.exists():
            found = True
            shutil.rmtree(path, ignore_errors=True)
    return found


def close_machine(now: float | None = None) -> None:
    """The gate is closed for the whole machine (opt-out, traces off, managed settings…): move
    the watermark and delete stored batches and parser state. Nothing at all happens (no file
    is created) on a machine that never ran the trace hook."""
    if not traces_dir().exists():
        return
    bump_watermark(None, now, closed=True)
    if purge():
        log("trace capture is off: stored batches and transcript state deleted")


# --------------------------------------------------------------------------- spans


def load_hook(options: dict | None = None, state: Path | None = None) -> Any:
    """A fresh instance of the vendored Langfuse hook, configured through
    ``forgebench_langfuse_otlp.OPTIONS`` (never the environment), with ForgeBench's wrappers:
    turns before the consent watermark are skipped, emission keys reach the span ids, the
    state save waits for ``commit``, and its log gets no content or paths."""
    state = private_dir(state or traces_dir() / "state")
    otlp.OPTIONS.clear()
    otlp.OPTIONS.update(otlp.DEFAULT_OPTIONS)
    otlp.OPTIONS.update(options or {})
    otlp.OPTIONS["CC_LANGFUSE_STATE_DIR"] = str(state)
    otlp.OPTIONS["CC_LANGFUSE_CAPTURE_IMAGES"] = "false"  # never images
    name = f"forgebench_vendored_langfuse_hook_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, VENDORED_HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if Path(module.STATE_DIR) != state:
        # Upstream falls back to ~/.claude/state (the official Langfuse plugin's folder) when
        # ours is unusable: transcript rows would land there, shared and never purged.
        raise StateFolderUnusable("the trace state folder is not usable")
    _wrap(module)
    return module


class StateFolderUnusable(RuntimeError):
    pass


def _log_category(message: Any) -> str:
    """The fixed part of a vendored log line (before the first ``:``): never the exception text,
    paths or ids after it."""
    return str(message).split(":", 1)[0].split("(", 1)[0].strip()[:60]


COMPACT_BOUNDARY = "compact_boundary"
COMPACT_TEXT = "This session is being continued from a previous conversation"
# What a turn that opens with a compaction summary of earlier content (from before consent, or
# not placed) carries instead of the summary; the rest of that turn (its replies) is sent.
COMPACT_PLACEHOLDER = "[compaction summary not sent: it covers conversation from before consent]"


def is_compaction_summary(row: dict) -> bool:
    """A user row Claude Code writes when it compacts the conversation (auto or ``/compact``):
    flagged ``isCompactSummary`` (older builds: ``isVisibleInTranscriptOnly``), or starting with
    the summary's fixed opening. Its text summarises every earlier row of the transcript."""
    if row.get("isCompactSummary") or (row.get("type") == "user" and row.get("isVisibleInTranscriptOnly")):
        return True
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = next((b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), None)
    return isinstance(content, str) and content.lstrip().startswith(COMPACT_TEXT)


def compaction_starts(hook: Any, transcript: Path) -> dict[str, float | None]:
    """For each compaction summary in the whole transcript: the earliest start of anything it
    summarises, i.e. of every message row before it in this file (forked or resumed content
    included), and its own. A summary is a prompt-like user row that ``is_compaction_summary``,
    or the message row right after a ``compact_boundary`` row whose ``parentUuid`` is that
    boundary (a boundary followed by anything else marks nothing: that row is an ordinary
    prompt). None ("unknown", never assumed after consent) when the summary or a row before it
    has no timestamp, when no message row comes before it in this file (a file that starts at
    the compaction: what it summarises is not here), or when its boundary names a
    ``logicalParentUuid`` (the last row it summarises) that is not in this file. A boundary
    without one (older Claude Code builds) is not checked for it."""
    rows = hook.read_subagent_jsonl(transcript) or []
    out: dict[str, float | None] = {}
    earliest: float | None = math.inf
    seen: set = set()
    boundary: dict | None = None  # a compact_boundary no message row has followed yet
    for row in rows:
        if not isinstance(row, dict):
            continue
        uuid_ = row.get("uuid") if isinstance(row.get("uuid"), str) and row.get("uuid") else None
        if row.get("type") == "system" and row.get("subtype") == COMPACT_BOUNDARY:
            boundary = row
            if uuid_:
                seen.add(uuid_)
            continue
        role = hook.get_user_or_assistant_role_from_row(row)
        if role not in ("user", "assistant"):
            if uuid_:
                seen.add(uuid_)
            continue
        stamp = hook.parse_timestamp(row)
        own = stamp.timestamp() if stamp is not None else None
        prompt = (role == "user" and not row.get("isMeta") and not hook.is_tool_result(row)
                  and not hook.is_task_notification_row(row))
        linked = (boundary is not None and isinstance(boundary.get("uuid"), str) and bool(boundary.get("uuid"))
                  and row.get("parentUuid") == boundary.get("uuid"))
        if prompt and (is_compaction_summary(row) or linked):
            unknown = (earliest is None or earliest == math.inf or own is None
                       or (boundary is not None and boundary.get("logicalParentUuid") is not None
                           and boundary.get("logicalParentUuid") not in seen))
            if uuid_:
                out[uuid_] = None if unknown else min(earliest, own)
        boundary = None
        if earliest is not None:
            earliest = None if own is None else min(earliest, own)
        if uuid_:
            seen.add(uuid_)
    return out


def _wrap(hook: Any) -> None:
    """Module attributes the vendored code looks up at call time; the vendored file is unchanged."""
    context: dict[str, Any] = {"watermark": None, "pending": None, "skipped": 0, "history_cut": {},
                               "summaries": {}, "cut": 0, "depth": 0, "summaries_cut": 0,
                               "subagent_filter": None}
    hook._forgebench = context
    real_emit_turn = hook.emit_turn
    real_save = hook.save_session_state
    real_build_history = hook.build_session_history
    real_turn_messages = hook.build_turn_history_messages
    real_turn_observations = hook.emit_turn_observations
    real_generation = hook.emit_generation_observation
    real_subagent = hook.emit_subagent_observations
    real_build_turns = hook.build_turns

    SEND, CUT, SKIP = "send", "cut", "skip"

    def started_after(row: dict) -> bool:
        started = hook.parse_timestamp(row)
        return started is not None and started.timestamp() >= context["watermark"]

    def consent_of(turn: Any, summaries: dict | None = None) -> str:
        """SEND: the turn started after the watermark. SKIP: it started before (or has no start
        time: never assumed after). CUT: it opens with a compaction summary of earlier content
        (``compaction_starts``: from before the watermark, or unknown) but the summary itself was
        written after the watermark (auto-compaction in the middle of a turn, ``/compact`` and
        the reply): the summary is left out, the rest of the turn is sent."""
        summaries = context["summaries"] if summaries is None else summaries
        row = turn.user_msg
        uuid_ = row.get("uuid")
        if uuid_ in summaries or is_compaction_summary(row):
            started = summaries.get(uuid_)
            if started is not None and started >= context["watermark"]:
                return SEND
            return CUT if started_after(row) and turn.assistant_msgs else SKIP
        return SEND if started_after(row) else SKIP

    def before_consent(turn: Any) -> bool:
        return consent_of(turn) == SKIP

    def without_summary(turn: Any) -> Any:
        """The turn as sent: its user message (the summary) replaced by COMPACT_PLACEHOLDER; the
        uuid and times stay, so its ids and timing are upstream's."""
        message = turn.user_msg.get("message") if isinstance(turn.user_msg.get("message"), dict) else {}
        row = {**turn.user_msg, "message": {**message, "role": "user", "content": COMPACT_PLACEHOLDER}}
        return dataclasses.replace(turn, user_msg=row)

    def emit_turn(langfuse, session_id, turn_num, turn, *args, progress=None, **kwargs):
        otlp.set_emission_key(None)  # the root (if any) is the next span: no stale key
        if context["watermark"] is None:
            return real_emit_turn(langfuse, session_id, turn_num, turn, *args, progress=progress, **kwargs)
        verdict = consent_of(turn)
        if verdict == SKIP:
            context["skipped"] += 1
            return dict(progress or {})  # consumed, never sent
        if verdict == CUT:
            turn = without_summary(turn)
            context["summaries_cut"] += 1
        context["cut"] = context["history_cut"].get(turn.user_msg.get("uuid"), 0)
        try:
            return real_emit_turn(langfuse, session_id, turn_num, turn, *args, progress=progress, **kwargs)
        finally:
            context["cut"] = 0

    def emit_subagent_observations(langfuse, parent_otel_span, subagent, *args, **kwargs):
        """A subagent's (or workflow agent's) own transcript, by the same rule as the main one:
        its turns that started before the watermark (rows copied from an earlier conversation
        keep their times) are left out, of its spans and of its later turns' history; a
        compaction summary of earlier content is cut (``consent_of``)."""
        if context["watermark"] is None:
            return real_subagent(langfuse, parent_otel_span, subagent, *args, **kwargs)
        path = subagent.get("path") if isinstance(subagent, dict) else None
        summaries = compaction_starts(hook, path) if isinstance(path, Path) else {}
        previous = context["subagent_filter"]
        context["subagent_filter"] = summaries  # used by this agent's own build_turns call
        try:
            return real_subagent(langfuse, parent_otel_span, subagent, *args, **kwargs)
        finally:
            context["subagent_filter"] = previous

    def build_turns(rows, *args, **kwargs):
        turns = real_build_turns(rows, *args, **kwargs)
        summaries, context["subagent_filter"] = context["subagent_filter"], None
        if summaries is None:
            return turns  # the main transcript: emit_turn and ConsentHistory decide
        kept = []
        for turn in turns:
            verdict = consent_of(turn, summaries)
            if verdict == SKIP:
                context["skipped"] += 1
            else:
                kept.append(without_summary(turn) if verdict == CUT else turn)
        return kept

    def emit_turn_observations(*args, **kwargs):
        context["depth"] += 1  # 1: the turn's own steps; deeper: a subagent's or workflow agent's
        try:
            return real_turn_observations(*args, **kwargs)
        finally:
            context["depth"] -= 1

    def emit_generation_observation(*args, **kwargs):
        observation = real_generation(*args, **kwargs)
        if context["depth"] == 1 and context["cut"]:
            # counted in history_trimmed (prepare_span): only the turn's own generations carry
            # the cut session history; a subagent's history comes from its own transcript
            span = getattr(observation, "_otel_span", None)
            if span is not None:
                span.forgebench_history_cut = context["cut"]
        return observation

    class ConsentHistory(hook.SessionHistory):
        """Upstream's session history without the messages of turns from before the watermark:
        content from before consent, or from while traces were off, never rides in a later
        turn's generation input. Leading system messages stay. The number of messages left out
        is recorded per turn (sent in ``history_trimmed``)."""

        cut_ranges: list = []

        def prefix_for_turn(self, user_row_uuid: Any):
            prefix = super().prefix_for_turn(user_row_uuid)
            if prefix is None:
                return None
            lead = 0
            while lead < len(prefix) and isinstance(prefix[lead], dict) and prefix[lead].get("role") == "system":
                lead += 1
            kept = [m for i, m in enumerate(prefix)
                    if i < lead or not any(start <= i < end for start, end in self.cut_ranges)]
            context["history_cut"][user_row_uuid] = len(prefix) - len(kept)
            return kept

    def build_session_history(*args, **kwargs):
        if context["watermark"] is None:
            return real_build_history(*args, **kwargs)
        seen: list[tuple[Any, int]] = []

        def turn_messages(turn):
            messages = real_turn_messages(turn)
            seen.append((turn, len(messages)))
            return messages

        hook.build_turn_history_messages = turn_messages  # observes upstream's own walk, in order
        try:
            history = real_build_history(*args, **kwargs)
        finally:
            hook.build_turn_history_messages = real_turn_messages
        if history is None:
            return None
        consented = ConsentHistory(messages=history.messages,
                                   start_index_by_user_row_uuid=history.start_index_by_user_row_uuid)
        consented.cut_ranges, index = [], 0
        for turn, count in seen:
            verdict = consent_of(turn)
            if verdict == SKIP:
                consented.cut_ranges.append((index, index + count))
            elif verdict == CUT:
                consented.cut_ranges.append((index, index + 1))  # the summary (the turn's user message) only
            index += count
        return consented

    class EmissionCursor(hook.EmissionCursor):
        def should_emit(self, key: str, complete: bool = True) -> bool:
            allowed = super().should_emit(key, complete)
            otlp.set_emission_key(key if allowed else None)
            return allowed

    def save_session_state(global_state, key, session_state):
        if context["pending"] is None:
            real_save(global_state, key, session_state)
        else:
            context["pending"].append((key, session_state))

    hook.emit_turn = emit_turn
    hook.emit_turn_observations = emit_turn_observations
    hook.emit_generation_observation = emit_generation_observation
    hook.emit_subagent_observations = emit_subagent_observations
    hook.build_turns = build_turns
    hook.build_session_history = build_session_history
    hook.EmissionCursor = EmissionCursor
    hook.save_session_state = save_session_state
    hook._forgebench_real_save = real_save
    hook.info = lambda message: log(f"parser: {_log_category(message)}")
    hook.debug = lambda message: None


def hook_config(hook: Any) -> Any:
    """Upstream's ``get_langfuse_config`` without keys and without a user id."""
    trace_seed = hook._opt("CC_LANGFUSE_TRACE_SEED") or None
    parent_trace_id, parent_span_id = hook.get_parent_trace_context_from_env()
    if parent_trace_id is not None:
        trace_seed = None
    return hook.LangfuseConfig(public_key="", secret_key="", host="", user_id=None, trace_seed=trace_seed,
                               parent_trace_id=parent_trace_id, parent_span_id=parent_span_id)


def collect(hook: Any, session_id: str, transcript: Path, session_end: bool,
            not_before: float | None = None) -> tuple[list[dict], Callable[[], None]]:
    """One hook firing: the spans upstream would export now (turns that started before
    ``not_before`` skipped), encoded as OTLP/JSON spans, and ``commit``, which saves the
    parser's state. Call ``commit`` only once the spans are safely stashed."""
    context = hook._forgebench
    context["watermark"], context["pending"], context["skipped"] = not_before, [], 0
    context["summaries_cut"] = 0
    context["history_cut"] = {}
    context["summaries"] = {} if not_before is None else compaction_starts(hook, transcript)
    try:
        client = hook.Langfuse()
        hook.emit_new_turns_from_transcript(client, hook_config(hook), session_id, transcript,
                                            flush_deferred_agent_turns=session_end)
    finally:
        pending, context["pending"], context["watermark"] = context["pending"], None, None
        context["summaries"] = {}
    if context["skipped"]:
        log(f"{context['skipped']} turn(s) from before consent skipped, not sent")
    if context["summaries_cut"]:
        log(f"{context['summaries_cut']} compaction summary(ies) of earlier content left out, the rest of the turn sent")
    spans = [prepare_span(otlp.encode_span(span), getattr(span, "forgebench_history_cut", 0))
             for span in client.finished_spans]

    def commit() -> None:
        for key, session_state in pending:
            with hook.FileLock(hook.LOCK_FILE):
                hook._forgebench_real_save(hook.load_hook_state(), key, session_state)
        with contextlib.suppress(OSError):
            os.chmod(hook.STATE_FILE, 0o600)

    return spans, commit


def collect_spans(hook: Any, session_id: str, transcript: Path, session_end: bool,
                  not_before: float | None = None) -> list[dict]:
    """``collect`` and commit at once (tests and parity)."""
    spans, commit = collect(hook, session_id, transcript, session_end, not_before)
    commit()
    return spans


def _string_attr(span: dict, key: str) -> str | None:
    for attr in span["attributes"]:
        if attr["key"] == key:
            value = attr["value"].get("stringValue")
            return value if isinstance(value, str) else None
    return None


def _longest_string(value: Any) -> tuple[Any, Any, int] | None:
    """``(container, index or key, encoded length)`` of the longest string value (not a dict
    key) in ``value``, the first one in document order on a tie."""
    best: tuple[Any, Any, int] | None = None

    def visit(node: Any) -> None:
        nonlocal best
        items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
        for k, v in items:
            if isinstance(v, str):
                size = len(json.dumps(v))
                if best is None or size > best[2]:
                    best = (node, k, size)
            elif isinstance(v, (dict, list)):
                visit(v)

    visit(value)
    return best


def _truncate_strings(value: Any, cap: int) -> Any:
    """Cut the longest strings of ``value`` (at a character boundary, ending with
    TRUNCATED_MARK) until its JSON is at most ``cap`` characters, or nothing more can be cut."""
    while True:
        excess = len(json.dumps(value)) - cap
        if excess <= 0:
            return value
        found = _longest_string(value)
        if found is None:
            return value
        container, index, encoded = found
        text = container[index]
        per_char = max(1.0, (encoded - 2) / max(1, len(text)))
        keep = max(0, len(text) - int((excess + len(TRUNCATED_MARK) + 24) / per_char) - 1)
        cut = text[:keep] + TRUNCATED_MARK.format(n=len(text) - keep)
        if len(json.dumps(cut)) >= encoded:
            return value  # only short strings left: nothing more to gain
        container[index] = cut


def trim_history(text: str, cap: int = MAX_FIELD_CHARS) -> tuple[str, int]:
    """A generation's input history (a JSON list of chat messages) cut to ``cap`` characters:
    first its oldest messages are dropped (leading ``system`` messages and the newest message are
    always kept); if it is still too long, the longest strings in what is left are cut at a
    character boundary and end with ``[... truncated N characters]``. The JSON stays valid and is
    serialised exactly as the SDK serialises (``json.dumps`` defaults). Returns ``(text, number
    of messages dropped)``. Text that fits, or is not a JSON list, is returned unchanged.
    Deterministic, so a resend stays byte-identical."""
    if len(text) <= cap:
        return text, 0
    try:
        messages = json.loads(text)
    except ValueError:
        return text, 0
    if not isinstance(messages, list) or not messages:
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
    kept = messages[:lead] + messages[lead + dropped:]
    if total > cap:
        kept = _truncate_strings(kept, cap)
    return json.dumps(kept), dropped


def prepare_span(span: dict, history_cut: int = 0) -> dict:
    """What leaves the machine: no local-path or identity metadata (``DROPPED_METADATA``), and a
    generation's input history within ``MAX_FIELD_CHARS`` (oldest messages dropped; then long
    strings cut). ``langfuse.observation.metadata.history_trimmed`` counts every message left out
    of the history: ``history_cut`` (messages of turns from before consent, already left out by
    the parser wrapper) plus the ones dropped for size."""
    span["attributes"] = [a for a in span["attributes"]
                          if not (a["key"].startswith(METADATA_PREFIX)
                                  and a["key"][len(METADATA_PREFIX):] in DROPPED_METADATA)]
    if _string_attr(span, TYPE_ATTR) == "generation":
        text = _string_attr(span, INPUT_ATTR)
        dropped = 0
        if text is not None and len(text) > MAX_FIELD_CHARS:
            trimmed, dropped = trim_history(text)
            if trimmed != text:
                for attr in span["attributes"]:
                    if attr["key"] == INPUT_ATTR:
                        attr["value"] = {"stringValue": trimmed}
        if dropped + history_cut:
            span["attributes"].append({"key": TRIMMED_ATTR, "value": otlp.any_value(dropped + history_cut)})
    return span


def resource_attributes(device: str, session_id: str) -> dict:
    instance = uuid.UUID(hashlib.sha256(f"{device}:{session_id}".encode()).hexdigest()[:32], version=4)
    return {**otlp.sdk_resource_attributes(str(instance)),
            SOURCE_ATTR: SOURCE, DEVICE_ATTR: device, "session.id": session_id}


def encode_body(spans: list[dict], resource: dict) -> bytes:
    return json.dumps(otlp.encode_request(spans, resource), separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _span_type(span: dict) -> str:
    return _string_attr(span, TYPE_ATTR) or "span"


def batches(spans: list[dict], resource: dict) -> list[bytes]:
    """Request bodies, in span order, each at most MAX_BATCH_SPANS spans and MAX_BATCH_BYTES
    bytes. A span that cannot fit in a request on its own (after ``prepare_span``) is left out
    and logged (its type and size only): a request over the cap is never sent."""
    out: list[bytes] = []
    current: list[dict] = []
    empty = len(encode_body([], resource))
    size = empty
    for span in spans:
        span_size = len(json.dumps(span, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + 1
        if empty + span_size > MAX_BATCH_BYTES:
            log(f"a {_span_type(span)} span left out: {span_size} bytes, over the {MAX_BATCH_BYTES}-byte request cap")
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
    Raises TimeoutError when it is not acquired within ``timeout`` seconds. The file's mtime
    is its last use (``sweep_locks``)."""
    private_dir(path.parent)
    # 0600 whatever the umask and whoever creates it first (``announce`` runs outside private_umask)
    handle = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600), "a+b")
    with contextlib.suppress(OSError):
        if hasattr(os, "fchmod"):  # the opened file itself, never a path swapped after the open
            os.fchmod(handle.fileno(), 0o600)
        else:  # Windows before Python 3.13
            os.chmod(path, 0o600)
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
            with contextlib.suppress(OSError):
                os.utime(path)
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
            with contextlib.suppress(OSError):
                os.utime(path)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def state_lock() -> contextlib.AbstractContextManager:
    """Windows: the vendored parser's own state lock is a no-op without ``fcntl``, so every
    session's load-and-save of the shared state file is serialised here. POSIX: not needed."""
    if is_windows():
        return file_lock(traces_dir() / "locks" / "state.lock", SESSION_END_LOCK_TIMEOUT)
    return contextlib.nullcontext()


def sweep_locks(now: float | None = None) -> None:
    """Session lock files unused for LOCK_MAX_AGE are removed."""
    now = time.time() if now is None else now
    with contextlib.suppress(OSError):
        for path in (traces_dir() / "locks").glob("session-*.lock"):
            with contextlib.suppress(OSError):
                if now - path.stat().st_mtime > LOCK_MAX_AGE:
                    path.unlink()


# --------------------------------------------------------------------------- outbox


def _batch_files(directory: Path) -> list[Path]:
    try:
        return sorted(p for p in directory.glob("*.json") if p.name != "meta.json")
    except OSError:
        return []


def stash(directory: Path, body: bytes) -> Path:
    """Write a batch to the outbox (0600, atomic). Name: a sequence number (never lower than
    the newest stashed one, so a clock step back keeps the order) + content hash."""
    private_dir(directory)
    existing = _batch_files(directory)
    last = int(existing[-1].name.split("-", 1)[0]) if existing and existing[-1].name.split("-", 1)[0].isdigit() else 0
    sequence = max(time.time_ns(), last + 1)
    target = directory / f"{sequence:020d}-{hashlib.sha256(body).hexdigest()[:16]}.json"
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


def _meta_path(directory: Path) -> Path:
    return directory / "meta.json"


def load_meta(directory: Path) -> dict:
    try:
        value = json.loads(_meta_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


BUSY_KEY = "busy_until"  # in meta.json: the server asked every batch to wait (429/503 Retry-After)


def save_meta(directory: Path, meta: dict) -> None:
    names = {p.name for p in _batch_files(directory)} | {BUSY_KEY}
    meta = {k: v for k, v in meta.items() if k in names}
    with contextlib.suppress(OSError):
        if meta:
            otel.write_json(_meta_path(directory), meta)
        else:
            _meta_path(directory).unlink(missing_ok=True)


def prune(directory: Path, now: float | None = None) -> None:
    """Drop stashed batches older than OUTBOX_MAX_AGE, then the oldest beyond OUTBOX_MAX_FILES
    or OUTBOX_MAX_BYTES; and leftover temporary files."""
    now = time.time() if now is None else now
    keep: list[tuple[Path, int]] = []
    for path in _batch_files(directory):
        try:
            stat = path.stat()
            if now - stat.st_mtime > OUTBOX_MAX_AGE:
                path.unlink()
                log(f"dropped stashed batch {path.name}: older than {OUTBOX_MAX_AGE // 86400} days")
                continue
        except OSError:
            continue
        keep.append((path, stat.st_size))
    total = sum(size for _, size in keep)
    while keep and (len(keep) > OUTBOX_MAX_FILES or total > OUTBOX_MAX_BYTES):
        path, size = keep.pop(0)
        with contextlib.suppress(OSError):
            path.unlink()
        total -= size
        log(f"dropped stashed batch {path.name}: outbox over {OUTBOX_MAX_FILES} batches or {OUTBOX_MAX_BYTES} bytes")
    with contextlib.suppress(OSError):
        for tmp in directory.glob(".stash-*"):
            if now - tmp.stat().st_mtime > 3600:
                tmp.unlink()


def drop_other_outboxes(directory: Path, now: float | None = None) -> None:
    """Batches stashed for this endpoint under another key are deleted, never sent with this key.
    Another endpoint's batches are not touched (never sent here either), except by the age and
    size bounds."""
    with contextlib.suppress(OSError):
        for other in directory.parent.iterdir():
            if other != directory and other.is_dir():
                count = len(_batch_files(other))
                shutil.rmtree(other, ignore_errors=True)
                if count:
                    log(f"deleted {count} stashed batch(es) of another key, not sent")
    with contextlib.suppress(OSError):
        for endpoint in directory.parent.parent.iterdir():
            if endpoint != directory.parent and endpoint.is_dir():
                for other in endpoint.iterdir():
                    if other.is_dir():
                        prune(other, now)
                        save_meta(other, load_meta(other))
                        with contextlib.suppress(OSError):
                            other.rmdir()  # only when empty
                with contextlib.suppress(OSError):
                    endpoint.rmdir()


# --------------------------------------------------------------------------- sender


class Result(NamedTuple):
    outcome: str  # sent, hold, drop, retry, offline
    detail: str = ""
    status: int = 0
    retry_after: float = 0.0
    no_consent: bool = False  # every span refused: the server holds no transcript consent now


# The control plane's reason when the capture policy does not admit hook turns now (FB-2166,
# apps/control-plane/app/routers/telemetry.py: mode off, or no ``transcript`` flag).
NO_CONSENT = "full-transcript capture is not enabled"


def span_count(body: bytes) -> int:
    """Spans in one of our own batches (0 if it cannot be read)."""
    try:
        data = json.loads(body)
        return sum(len(scope.get("spans") or []) for resource in data.get("resourceSpans") or []
                   for scope in resource.get("scopeSpans") or [])
    except (ValueError, TypeError, AttributeError):
        return 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer, never followed: the key never goes to another address."""

    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


def _opener(endpoint: str) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_NoRedirect()]
    if endpoint.startswith("https:"):
        # FB-2196: the OS trust store and FORGEBENCH_CA_BUNDLE, as the plugin's other HTTPS calls
        handlers.append(urllib.request.HTTPSHandler(context=forgebench_tls.context()))
    with contextlib.suppress(ValueError):
        if urllib.parse.urlsplit(endpoint).hostname in otel.rules.LOOPBACK:
            # FB-2237's rule (otel.http): a proxy, which a repository can name, would read the key on http
            handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def retry_after(headers: Any) -> float:
    """Seconds from a ``Retry-After`` header (seconds or an HTTP date), 0 if none, capped."""
    value = (headers.get("Retry-After") if headers is not None else None) or ""
    value = value.strip()
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, IndexError, OverflowError):
            return 0.0
    return max(0.0, min(seconds, MAX_RETRY_AFTER))


def post_timeout(body: bytes) -> float:
    """The whole request must finish in this time (socket send included): longer for a larger
    body, so slow links still deliver large batches."""
    return POST_TIMEOUT + len(body) / POST_TIMEOUT_CHUNK


def post(endpoint: str, key: str, device: str, body: bytes, timeout: float | None = None) -> Result:
    """One POST. ``sent``: 2xx with an OTLP acknowledgment (detail counts rejected spans, if any).
    ``hold``: 401 (the key may be valid again). ``drop``: other 4xx (resending the same bytes
    cannot help). ``retry``: 5xx, 429, a redirect, 404/405/408/425 (a server that does not
    have the route yet), or a 2xx that is not an OTLP answer. ``offline``: no HTTP answer."""
    request = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
        DEVICE_HEADER: device,
        SOURCE_HEADER: SOURCE,
        "User-Agent": USER_AGENT,
    })
    try:
        with _opener(endpoint).open(request, timeout=timeout or post_timeout(body)) as response:
            status = response.status
            text = response.read((1 << 20) + 1)
    except urllib.error.HTTPError as exc:
        code, wait = exc.code, retry_after(exc.headers)
        with contextlib.suppress(Exception):
            exc.close()
        if code >= 500 or code in RETRY_STATUSES:
            return Result("retry", f"HTTP {code}", code, wait)
        if code == 401:
            return Result("hold", f"HTTP {code}", code)
        return Result("drop", f"HTTP {code}", code)
    except Exception as exc:  # noqa: BLE001 - URLError, timeouts, connection resets, TLS errors
        return Result("offline", type(exc).__name__)
    if not 200 <= status < 300:
        return Result("retry", f"HTTP {status}", status)
    try:
        rejected, message = parse_ack(text)
    except ValueError:
        return Result("retry", f"HTTP {status} without an OTLP answer", status)
    if rejected:
        if NO_CONSENT in message and rejected >= span_count(body) > 0:
            return Result("sent", f"{rejected} span(s) rejected: no transcript consent on the server",
                          status, no_consent=True)
        return Result("sent", f"{rejected} span(s) rejected", status)
    return Result("sent", "", status)


def parse_ack(text: bytes) -> tuple[int, str]:
    if len(text) > 1 << 20:
        raise ValueError("OTLP acknowledgment is too large")
    answer = json.loads(text)
    if not isinstance(answer, dict) or answer.keys() - {"partialSuccess"}:
        raise ValueError("expected ExportTraceServiceResponse")
    partial = answer.get("partialSuccess", {})
    if not isinstance(partial, dict) or partial.keys() - {"rejectedSpans", "errorMessage"}:
        raise ValueError("invalid partialSuccess")
    rejected = partial.get("rejectedSpans", 0)
    if isinstance(rejected, str) and rejected.isascii() and rejected.isdecimal() and len(rejected) <= 19:
        rejected = int(rejected)  # ProtoJSON serializes int64 as a decimal string
    message = partial.get("errorMessage", "")
    if type(rejected) is not int or not 0 <= rejected < 2**63 or not isinstance(message, str):
        raise ValueError("invalid partialSuccess fields")
    return rejected, message


def _inline_retry(result: Result) -> bool:
    return result.outcome == "offline" or (result.outcome == "retry" and (
        result.status >= 500 or result.status in (408, 429)))


def send_with_retry(endpoint: str, key: str, device: str, body: bytes, sleep=time.sleep) -> Result:
    """Up to 1 + len(BACKOFF) tries within this firing for network errors, 5xx, 408 and 429,
    waiting BACKOFF or the server's Retry-After, whichever is longer; a Retry-After longer than
    MAX_INLINE_WAIT is left for a later firing."""
    result = post(endpoint, key, device, body)
    for wait in BACKOFF:
        if not _inline_retry(result):
            break
        wait = max(wait, result.retry_after)
        if wait > MAX_INLINE_WAIT:
            break
        sleep(wait)
        result = post(endpoint, key, device, body)
    return result


def attempt_backoff(attempts: int) -> float:
    return min(ATTEMPT_BACKOFF * 2 ** max(0, attempts - 1), MAX_RETRY_AFTER)


def drain(endpoint: str, key: str, device: str, sleep=time.sleep, now: float | None = None) -> int:
    """Send the stashed batches of this endpoint and key, oldest first, each byte for byte as
    stashed. Returns the number of batches that left the outbox (sent, refused or given up).

    No answer (offline): stop, everything stays. 401: stop, everything stays. A retryable
    answer backs that batch off (Retry-After honoured) and later batches still go, except after
    429/503 (the server is busy: with a Retry-After, no batch is tried before it ends). It counts
    as an attempt against that batch only when another batch was sent in the same drain (then the
    failure is the batch's own); after MAX_ATTEMPTS such attempts the batch is dropped and logged.
    When nothing gets through (PROBE_FAILURES retryable answers in a row and nothing sent: an
    outage, a captive portal, a route not deployed yet) the drain stops and nothing counts, as
    when offline: the batches stay up to OUTBOX_MAX_AGE."""
    now = time.time() if now is None else now
    directory = outbox_dir(endpoint, key)
    drop_other_outboxes(directory, now)
    prune(directory, now)
    meta = load_meta(directory)
    done = 0
    if _number(meta.get(BUSY_KEY)) > now:
        return 0  # the server asked for a pause: nothing is tried before it ends
    meta.pop(BUSY_KEY, None)
    failed: list[tuple[Path, Result]] = []
    sent = refused = False
    try:
        for path in _batch_files(directory):
            entry = meta.get(path.name) if isinstance(meta.get(path.name), dict) else {}
            if _number(entry.get("next")) > now:
                continue  # backing off; later batches are not held up
            try:
                body = path.read_bytes()
            except OSError:
                continue
            result = send_with_retry(endpoint, key, device, body, sleep=sleep)
            if result.outcome in ("sent", "drop"):
                if result.outcome == "drop":
                    log(f"batch {path.name} refused, not resent: {result.detail}")
                else:
                    sent = True
                    refused = refused or result.no_consent
                    if result.detail:
                        log(f"batch {path.name} sent; {result.detail}")
                with contextlib.suppress(OSError):
                    path.unlink()
                meta.pop(path.name, None)
                done += 1
                continue
            if result.outcome == "hold":
                log(f"batch {path.name} kept: the reporting key was refused ({result.detail})")
                break
            if result.outcome == "offline":
                log(f"batch {path.name} kept for the next run: {result.detail}")
                break
            failures = int(_number(entry.get("failures"))) + 1
            meta[path.name] = {**entry, "failures": failures,
                               "next": now + max(result.retry_after, attempt_backoff(failures))}
            if result.status in THROTTLED:
                log(f"batch {path.name} kept: the server is busy ({result.detail})")
                if result.retry_after:
                    meta[BUSY_KEY] = now + result.retry_after
                break
            failed.append((path, result))
            if not sent and len(failed) >= PROBE_FAILURES:
                break  # nothing gets through: the server, not a batch
        for path, result in failed:
            if not sent:
                log(f"batch {path.name} kept, nothing got through ({result.detail}); no attempt counted")
                continue
            entry = meta[path.name]
            attempts = int(_number(entry.get("attempts"))) + 1
            if attempts >= MAX_ATTEMPTS:
                with contextlib.suppress(OSError):
                    path.unlink()
                meta.pop(path.name, None)
                done += 1
                log(f"batch {path.name} dropped after {attempts} attempts while other batches were sent: {result.detail}")
            else:
                entry["attempts"] = attempts
                log(f"batch {path.name} kept, attempt {attempts} of {MAX_ATTEMPTS}: {result.detail}")
    finally:
        save_meta(directory, meta)
    if refused:
        transcript_refused()
    return done


def transcript_refused() -> None:
    """The server refused a whole batch for want of transcript consent: its flag was cleared
    outside the plugin (a `forgebench setup --capture` PATCH without it, the console, a workspace
    rule, another key). What the plugin recorded is dropped and the plugin's exporter goes back to
    Claude Code's own trace export (no transcript content goes that way), so the hook sends no
    more refused turns and the next session start asks the server again (FB-2166)."""
    with contextlib.suppress(OSError, otel.Refused):
        otel.forget_transcript()
        if otel.reconcile_trace_mode(otel.settings_path(), False):
            log("the server holds no full-transcript consent: back to Claude Code's own trace export "
                "until it confirms it again")


# --------------------------------------------------------------------------- worker


def deferred_dir() -> Path:
    return traces_dir() / "deferred-ends"


def defer_session_end(session_id: str, transcript: Path) -> None:
    """A SessionEnd that could not get its session's lock: kept for a later firing, so the
    session's held async turns are still flushed."""
    directory = private_dir(deferred_dir())
    otel.write_json(directory / f"{_session_tag(session_id)}.json",
                    {"session_id": session_id, "transcript_path": str(transcript), "hook_event_name": "SessionEnd"})
    log("session end deferred to a later firing: the session is busy")


def process_session(hook: Any, target: tuple[str, str, str], session_id: str, transcript: Path,
                    session_end: bool, timeout: float) -> int | None:
    """Collect, stash, then commit the parser's state, under the session's lock. Returns the
    number of spans stashed, or None if processing was skipped."""
    endpoint, key, device = target
    lock = traces_dir() / "locks" / f"session-{_session_tag(session_id)}.lock"
    with file_lock(lock, timeout), state_lock():
        if not still_on():
            return None
        spans, commit = collect(hook, session_id, transcript, session_end, watermark(session_id))
        resource = resource_attributes(device, session_id)
        for body in batches(spans, resource):
            stash(outbox_dir(endpoint, key), body)
        commit()  # only now: a crash before this re-reads the same turns next time
    if spans:
        log(f"{len(spans)} span(s) stashed")
    return len(spans)


def replay_deferred_ends(hook: Any, target: tuple[str, str, str], now: float | None = None) -> None:
    now = time.time() if now is None else now
    with contextlib.suppress(OSError):
        for path in sorted(deferred_dir().glob("*.json")):
            try:
                if now - path.stat().st_mtime > OUTBOX_MAX_AGE:
                    path.unlink()
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                if process_session(hook, target, str(data["session_id"]), Path(data["transcript_path"]), True,
                                   DEFERRED_LOCK_TIMEOUT) is None:
                    continue
            except TimeoutError:
                continue  # still busy: next firing
            except OSError as exc:
                log(f"deferred session end kept for retry: {type(exc).__name__}")
                continue
            except Exception as exc:  # noqa: BLE001
                log(f"deferred session end dropped: {type(exc).__name__}")
            with contextlib.suppress(OSError):
                path.unlink()


def prune_pending(now: float | None = None) -> None:
    """Windows payload files a worker never picked up: removed after PENDING_MAX_AGE, and the
    oldest beyond PENDING_MAX_FILES."""
    now = time.time() if now is None else now
    directory = traces_dir() / "pending"
    try:
        files = sorted(directory.glob("payload-*.json"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for index, path in enumerate(files):
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime > PENDING_MAX_AGE or index < len(files) - PENDING_MAX_FILES:
                path.unlink()


@contextlib.contextmanager
def private_umask() -> Iterator[None]:
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


def close_session(payload: dict) -> None:
    """Only this session may not send (its environment says off): its own watermark moves, so
    its turns (which Claude Code may have exported itself) are never sent later, e.g. when it is
    resumed with the hook on. Nothing is deleted. Nothing happens on a configuration that never
    ran the trace hook."""
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id and traces_dir().exists():
        bump_watermark(session_id)


def run(payload: dict, target: tuple[str, str, str] | None = None, sleep=time.sleep) -> int:
    """The detached work for one hook firing. Returns the number of batches that left the
    outbox."""
    with private_umask():
        return _run(payload, target, sleep)


def _run(payload: dict, target: tuple[str, str, str] | None, sleep) -> int:
    if target is None:
        target, scope = gate()
        if target is None:
            if scope == MACHINE:
                close_machine()
            elif scope == SESSION:
                close_session(payload)
            return 0
    private_dir(traces_dir())
    note_profile()
    sweep_profiles()
    switch_account(target[0], target[1])
    try:
        hook = load_hook()
    except StateFolderUnusable:
        log("traces skipped: the trace state folder is not writable; nothing written elsewhere")
        return 0
    context = hook.get_session_id_and_transcript_path(payload)
    if context is not None:
        session_id, transcript = str(context[0]), context[1]
        session_end = hook.is_session_end_hook_payload(payload)
        try:
            process_session(hook, target, session_id, transcript, session_end,
                            SESSION_END_LOCK_TIMEOUT if session_end else SESSION_LOCK_TIMEOUT)
        except TimeoutError:
            if not session_end:
                raise
            defer_session_end(session_id, transcript)
    replay_deferred_ends(hook, target)
    prune_pending()
    sweep_locks()
    endpoint, key, device = target
    with file_lock(traces_dir() / "locks" / "outbox.lock", OUTBOX_LOCK_TIMEOUT):
        if not still_on():
            return 0
        if gate()[0] != target:  # a hold (``hold_reason``), a new key or address since the start
            return 0  # nothing deleted: the next firing decides
        return drain(endpoint, key, device, sleep=sleep)


def still_on() -> bool:
    """The saved settings re-read right before a transcript is read and before the outbox is
    sent: switched off while this worker ran (/config, another session), it reads and sends
    nothing; saved off, stored batches and parser state are deleted now (``close_machine``)."""
    state = cheap_state()
    if state == SAVED_OFF:
        close_machine()
    return state == ON


def safe_run(payload: dict) -> None:
    try:
        run(payload)
    except TimeoutError:
        log("skipped this firing: the session is busy")
    except Exception as exc:  # noqa: BLE001 - never fail, never print
        log(f"failed: {type(exc).__name__}")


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
    """Telemetry and Full-transcript traces both on, re-read from the saved settings now (a
    value saved off wins over this process's environment): the cheap first check, before
    anything is read or started. The worker checks everything again."""
    return cheap_state() == ON


def cheap_state() -> str:
    """ON (start the worker), SAVED_OFF (the saved settings say off: delete now), STALE_OFF (off
    only in this process's environment: this session's watermark moves), FOREIGN (another
    edition's exporter: nothing of the machine's, decided first) or UNKNOWN (unreadable settings,
    or held because whose exporter it is can't be told: ``owner_held``). With FOREIGN or held, an
    option saved off in this edition's own entry is recorded for this edition (``note_unowned_off``)."""
    settings = read_settings()
    if settings is None:
        return UNKNOWN
    try:
        otel.installation(settings)
    except otel.Refused:
        return UNKNOWN
    if foreign_exporter(settings):
        note_unowned_off(settings)
        return FOREIGN
    if owner_held(settings):
        note_unowned_off(settings)
        return UNKNOWN  # held: nothing deleted, no watermark moves
    states = (option_state("telemetry", settings), option_state(otel.TRANSCRIPT_OPTION, settings))
    return SAVED_OFF if SAVED_OFF in states else STALE_OFF if STALE_OFF in states else ON


def spawn_windows(payload: bytes) -> None:
    """Start ``worker <payload file>`` as a detached process with no console and no stdio. The
    payload file is removed again if the worker cannot be started."""
    directory = private_dir(traces_dir() / "pending")
    prune_pending()
    fd, path = tempfile.mkstemp(prefix="payload-", suffix=".json", dir=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    try:
        subprocess.Popen(  # noqa: S603 - our own script, fixed arguments
            [sys.executable, str(Path(__file__).absolute()), "worker", path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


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
    state = cheap_state()
    if state == SAVED_OFF:
        with contextlib.suppress(Exception), private_umask():
            close_machine()  # opt-out saved: stored batches and transcript state go now
    elif state == STALE_OFF:
        # off only in this session's environment (it started before the option was saved on,
        # so Claude Code may export its traces itself): this session's watermark moves; the
        # payload is read here, bounded, and nothing else is started
        with contextlib.suppress(Exception), private_umask():
            close_session(parse_payload(read_payload_windows() if is_windows() else launcher.read_payload()))
    if state != ON:
        return 0  # off, another edition's exporter, or the settings unreadable: no worker
    if is_windows():
        try:
            with private_umask():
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
        entry = None
        with contextlib.suppress(otel.Refused):
            entry, _ = otel.installation()
        otel.rules.drop_project_env(plugin_entry=entry)  # before anything reads the routing environment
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
