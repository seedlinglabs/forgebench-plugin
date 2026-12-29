#!/usr/bin/env python3
"""Turn Claude Code's native OpenTelemetry export to Forgebench on or off (FB-911).

Capture is opt-in: it starts only from an explicit user choice, the ``/forgebench:telemetry on``
command or the plugin's Telemetry setting switched on (default off), which the SessionStart hook applies. Needs no ``forgebench`` CLI. Python 3.10+, stdlib only.

    forgebench_otel.py status  [--url URL]
    forgebench_otel.py plan    [--url URL] [--traces on|off]
    forgebench_otel.py enable  --confirm CODE [--url URL] [--traces on|off]
    forgebench_otel.py traces  on|off --confirm CODE   (on)  /  traces off
    forgebench_otel.py disable [--url URL]

What it writes: the ``env`` keys of Claude Code's user settings file
(``$CLAUDE_CONFIG_DIR/settings.json``, else ``~/.claude/settings.json``) that point the
native exporter at ``<url>/v1/telemetry/otlp``. Every other setting is preserved, an
exporter that is not Forgebench's is left untouched (the command refuses), and managed
settings that already configure telemetry win (the command refuses and says so).

Compatible with the forgebench CLI: the same keys and values ``forgebench setup --tool
claude_code --capture otel`` writes, the same device id file, the same server capture
policy calls, and the CLI's ownership record, so either tool can change what the other
set up. The sign-in uses its own device label, so it never rotates the CLI's key.

``plan`` is the review step. It prints every key that will be written (the key masked)
and what Claude Code will send, and prints a confirmation code; ``enable`` refuses
without that code, so nothing is written before the fields were shown. "Configured" (the
settings file) and "received" (the server's own report) are shown separately by
``status``: a written file is not proof that anything arrived.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import html
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path, PurePath

sys.path.insert(0, str(Path(__file__).absolute().parent))
import forgebench_otel_headers as rules  # noqa: E402  (which address gets what)
import forgebench_sync_launcher as launcher  # noqa: E402  (same directory; URL rules)
import forgebench_tls  # noqa: E402

SOURCE = "claude_code"
OTEL_SUFFIX = rules.OTEL_SUFFIX
TRACE_BETA_KEY = "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"
TOOL_CONTENT_KEY = "OTEL_LOG_TOOL_CONTENT"
RESOURCE_KEY = "OTEL_RESOURCE_ATTRIBUTES"
IDENTITY_ATTR = "enduser.id"
DEVICE_ATTR = "forgebench.device.id"
# Exactly the CLI's hooks.OTEL_ENV_KEYS (its ownership digest is computed over these).
OTEL_ENV_KEYS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_METRICS_EXPORTER",
    "OTEL_TRACES_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_METRICS_INCLUDE_VERSION",
    "OTEL_LOGS_EXPORT_INTERVAL",
)
# Trace capture on, two ways (FB-2166; never both at once):
# - default: Claude Code's own trace export (FB-911), exactly what develop and
#   `forgebench setup --traces on` write: OTEL_TRACES_EXPORTER=otlp, TRACE_BETA_KEY and CONTENT_ON;
# - the plugin's Full-transcript traces setting (`transcript_traces`, default off) on: Claude
#   Code's own trace export off (OTEL_TRACES_EXPORTER=none, no TRACE_BETA_KEY, no TOOL_CONTENT_KEY)
#   and the plugin's Stop/SessionEnd hook (forgebench_traces.py) sends each turn as
#   Langfuse-shaped spans; the logs keep the prompt and tool details (HOOK_CONTENT_ON).
CONTENT_ON = {"OTEL_LOG_USER_PROMPTS": "1", "OTEL_LOG_TOOL_DETAILS": "1", TOOL_CONTENT_KEY: "1"}
CONTENT_OFF = {"OTEL_LOG_USER_PROMPTS": "false", "OTEL_LOG_TOOL_DETAILS": "false"}
NATIVE_TRACES_ON = {TRACE_BETA_KEY: "1", "OTEL_TRACES_EXPORTER": "otlp"}
HOOK_CONTENT_ON = {"OTEL_LOG_USER_PROMPTS": "1", "OTEL_LOG_TOOL_DETAILS": "1"}
# Keys only Claude Code's own trace export uses.
NATIVE_TRACE_KEYS = (TRACE_BETA_KEY, TOOL_CONTENT_KEY)
TRANSCRIPT_OPTION = "transcript_traces"  # the plugin's Full-transcript traces setting
# Keys whose presence in managed settings means the organisation controls telemetry.
MANAGED_TELEMETRY_KEYS = (*OTEL_ENV_KEYS, TRACE_BETA_KEY, *CONTENT_ON, RESOURCE_KEY)
OWNED_KEY = "capture_owned_otel_signatures"  # the CLI's ownership record
# The headers helper: with it the reporting key is not in settings.json, and export stops by
# itself once the plugin is uninstalled, disabled or switched off (see forgebench_otel_headers.py).
HELPER_SETTING = "otelHeadersHelper"
HELPER_SOURCE = Path(__file__).resolve().parent / "forgebench_otel_headers.py"
HELPER_CONFIG = "otel-helper.json"
KEY_FILE = "otel-key"
STATUS_FILE = "otel-status.json"  # what the session-start status line names; no secrets
DATA_ENV = ("CLAUDE_PLUGIN_DATA", "FORGEBENCH_PLUGIN_DATA")  # hooks; commands pass --data
CONFIGURED = "Configured: Claude Code exports"
PLAN_TTL = 15 * 60
LOGIN_TIMEOUT = 300
BROWSER_OPENED = "Browser: opened the sign-in page."
BROWSER_NOT_OPENED = "Browser: none could be opened here; open the link yourself."
DEVICE_LABEL_SUFFIX = "-claude-plugin"  # a key of its own: never rotates the CLI's
CLI_ENV_KEY = "FORGEBENCH_API_KEY"  # the CLI's own override, read before its credentials file
KEY_SOURCE = "key_source"  # in the status file: "cli" when the reporting key is the CLI's sign-in
FROM_CLI = "cli"
KEY_FROM_CLI = " · key from forgebench CLI"  # the status line's mark
CLI_KEY_NOTE = "Key: reusing the forgebench CLI's sign-in for this host; no browser needed."
FIELDS_SENT = (
    "Usage (always): model requests, token counts, cost estimate, durations, session id,"
    " your email, this device's id.",
    "Traces (--traces on): one trace per turn with your prompt, each model request (model,"
    " tokens, timing) and each tool call's command, file path or arguments and its"
    " output. Secrets are removed before storage; the workspace's PII policy applies.",
    "Model requests still go straight to Anthropic under your own subscription;"
    " Forgebench only receives this telemetry.",
)
# Instead of FIELDS_SENT[1] when the Full-transcript traces setting is on.
TRANSCRIPT_FIELDS = (
    "Traces (--traces on, Full-transcript traces on): one trace per turn, as the Langfuse Claude"
    " Code plugin shows it: your prompt, each model request with its full input history, reply,"
    " thinking and tokens, each tool call's input and its full output, subagents and skills;"
    " never images. Sent by the plugin's Stop and SessionEnd hook from the session transcript"
    " (Claude Code's own trace export stays off). Secrets are removed before storage; the"
    " workspace's PII policy applies."
)


class Refused(Exception):
    """A stop with a reason the person should read. Nothing was written."""


class StayedOff(Refused):
    """Telemetry was switched off while a sign-in waited: nothing to try again."""


# --------------------------------------------------------------------------- paths


def settings_path() -> Path:
    return rules.user_settings_path()


def state_dir() -> Path:
    """The forgebench CLI's state directory, shared on purpose (device id, ownership)."""
    return Path(os.environ.get("FORGEBENCH_STATE_DIR") or Path.home() / ".forgebench-session-reviewer")


def plugin_data() -> Path | None:
    """The plugin's data directory (deleted by Claude Code on uninstall), if known."""
    for name in DATA_ENV:
        value = os.environ.get(name, "").strip()
        if value and not value.startswith("${"):
            return Path(value)
    return None


def helper_path() -> Path:
    """Outside the plugin on purpose: it must still run after an uninstall to clean up."""
    return state_dir() / HELPER_SOURCE.name


def helper_command() -> str:
    return shlex.quote(str(helper_path()))


def helper_mode() -> bool:
    """The headers helper needs a POSIX shell and the plugin's data directory."""
    return os.name == "posix" and plugin_data() is not None


def managed_paths() -> list[Path]:
    return rules.managed_paths()


# --------------------------------------------------------------------------- files


def read_json(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc.strerror}") from None
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        raise Refused(f"{path} is not valid JSON; it was left untouched") from None
    if not isinstance(value, dict):
        raise Refused(f"{path} is not a JSON object; it was left untouched")
    return value


def write_json(path: Path, value: dict) -> None:
    """Atomic, 0600 (the settings carry a credential), same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".forgebench-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(value, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def device_id() -> str:
    """The CLI's device id file: one id per machine whichever tool set it up."""
    path = state_dir() / "device_id"
    try:
        existing = path.read_text().strip()
    except OSError:
        existing = ""
    if existing:
        return existing[:64]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    minted = str(uuid.uuid4())
    path.write_text(minted + "\n")
    os.chmod(path, 0o600)
    return minted


# --------------------------------------------------------------------------- env


def env_of(settings: dict) -> dict:
    env = settings.get("env")
    return dict(env) if isinstance(env, dict) else {}


def exporter_status(env: dict) -> str:
    """``absent``, ``ours`` (a Forgebench endpoint) or ``other``."""
    endpoint = env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not isinstance(endpoint, str):
        return "absent"
    return "ours" if endpoint.rstrip("/").endswith(OTEL_SUFFIX) else "other"


def managed_telemetry() -> list[str]:
    """Telemetry keys an organisation's managed settings already set."""
    found = []
    for path in managed_paths():
        try:
            env = env_of(read_json(path))
        except Refused:
            continue
        found += [f"{k} ({path})" for k in MANAGED_TELEMETRY_KEYS if k in env]
        try:
            if HELPER_SETTING in read_json(path):
                found.append(f"{HELPER_SETTING} ({path})")
        except Refused:
            pass
    return found


def _encode_attr(value: str) -> str:
    return value.replace("%", "%25").replace(",", "%2C").replace("=", "%3D")


def with_attr(existing: str | None, key: str, value: str | None) -> str | None:
    pairs = [p for p in (existing or "").split(",") if p.strip() and p.split("=", 1)[0].strip() != key]
    if value:
        pairs.append(f"{key}={_encode_attr(value)}")
    return ",".join(pairs) or None


def otel_env(url: str, key: str) -> dict:
    """The CLI's ``hooks.otel_env`` verbatim."""
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_TRACES_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": url.rstrip("/") + OTEL_SUFFIX,
        "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {key}",
        "OTEL_METRICS_INCLUDE_VERSION": "true",
        "OTEL_LOGS_EXPORT_INTERVAL": "5000",
    }


def apply_env(env: dict, url: str, key: str, email: str | None, device: str, traces: bool,
              transcript: bool = False) -> dict:
    """``env`` with Forgebench's exporter. ``traces`` on: Claude Code's own trace export (as
    develop and the CLI write it), or with ``transcript`` (the Full-transcript traces setting)
    the plugin's hook instead, with Claude Code's own trace export off. Never both."""
    out = dict(env)
    out.update(otel_env(url, key))
    if traces and not transcript:
        out.update({**NATIVE_TRACES_ON, **CONTENT_ON})
    else:
        for name in NATIVE_TRACE_KEYS:
            out.pop(name, None)
        out.update(HOOK_CONTENT_ON if traces else CONTENT_OFF)
    attrs = with_attr(out.get(RESOURCE_KEY), IDENTITY_ATTR, email)
    attrs = with_attr(attrs, DEVICE_ATTR, device)
    if attrs:
        out[RESOURCE_KEY] = attrs
    return out


def trace_exporters(env: dict) -> set[str]:
    """``OTEL_TRACES_EXPORTER`` is a comma-separated list (e.g. ``console,otlp``)."""
    return {p.strip().lower() for p in str(env.get("OTEL_TRACES_EXPORTER") or "").split(",") if p.strip()}


def has_native_traces(env: dict) -> bool:
    """Claude Code's own trace export is (partly) on in ``env``."""
    return any(k in env for k in NATIVE_TRACE_KEYS) or "otlp" in trace_exporters(env)


def traces_on(env: dict) -> bool:
    """Trace capture is on, either way: Claude Code's own trace export, or the plugin's hook
    (prompt content on with Claude Code's trace export off; the plugin writes both together)."""
    native = env.get(TRACE_BETA_KEY) == "1" and "otlp" in trace_exporters(env)
    return native or env.get("OTEL_LOG_USER_PROMPTS") == "1"


def hook_traces(env: dict) -> bool:
    """Traces on through the plugin's hook (Full-transcript traces), not Claude Code's export."""
    return traces_on(env) and not has_native_traces(env)


def with_trace_mode(env: dict, transcript: bool) -> dict:
    """``env`` (traces on) switched to the plugin's hook (``transcript``) or back to Claude
    Code's own trace export. Only the trace keys the plugin owns change; the rest is kept."""
    out = {k: v for k, v in env.items() if k not in NATIVE_TRACE_KEYS}
    if transcript:
        out.update({"OTEL_TRACES_EXPORTER": "none", **HOOK_CONTENT_ON})
    else:
        out.update({**NATIVE_TRACES_ON, **CONTENT_ON})
    return out


def plugin_root() -> Path:
    """This copy's plugin folder (what ``CLAUDE_PLUGIN_ROOT`` names for its hooks: they run
    ``${CLAUDE_PLUGIN_ROOT}/scripts/...``). Read from this file's own location, so an inherited
    or foreign ``CLAUDE_PLUGIN_ROOT`` can never point it at another copy."""
    return Path(__file__).resolve().parent.parent


def install_marketplace(root: PurePath | None = None) -> str | None:
    """The marketplace this copy was installed from: Claude Code installs a plugin in
    ``<config>/plugins/cache/<marketplace>/<plugin>/<version>/`` and keys its ``pluginConfigs``
    entry by that marketplace. Without ``root``: this file's path as it was run first (symlinks
    kept, so a version folder that is a symlink still names its marketplace), then
    ``plugin_root()`` (symlinks resolved). None when neither is such a folder: ``--plugin-dir``,
    a checkout, a version folder symlinked from elsewhere and run through its target, or an
    organisation-synced copy (``plugins/synced/<bucket>/...``); the caller then uses
    ``defaults.json``."""
    roots = (root,) if root is not None else (Path(os.path.abspath(__file__)).parent.parent, plugin_root())
    return rules.install_marketplace(*roots)


def own_plugin_entry() -> str:
    """This copy's ``pluginConfigs`` key, ``forgebench@<its marketplace>``: the marketplace it
    was installed from (``install_marketplace``), else the one release staging writes into
    ``defaults.json`` (prod ``forgebench``, dev ``forgebench-dev``, staging ``forgebench-staging``)."""
    return "forgebench@" + (install_marketplace() or launcher.manifest_default("marketplace") or "forgebench")


def installation(settings: dict | None = None) -> tuple[str, dict[str, str]]:
    try:
        return launcher.installation(managed_paths(), settings, install_marketplace())
    except rules.Held as exc:
        raise Refused(str(exc)) from None


TRANSCRIPT_ENV = "CLAUDE_PLUGIN_OPTION_" + TRANSCRIPT_OPTION.upper()  # in rules.SWITCH_ENV: a repository may switch it off, never on
ON, SAVED_OFF, STALE_OFF = "on", "saved-off", "stale-off"


def switch_state(name: str, options: dict[str, str]) -> str:
    """Effective switch for the resolved installation, including managed settings.
    A saved off wins over stale hook environment. Off only in the environment or
    edition default is session-scoped and must not purge the configuration's data.
    """
    saved = options.get(name)
    if saved is not None and not switch_word_on(saved):
        return SAVED_OFF
    value = os.environ.get(f"CLAUDE_PLUGIN_OPTION_{name.upper()}", "")
    if not launcher.is_unset(value):
        return ON if switch_word_on(value) else STALE_OFF
    return ON if saved is not None or switch_word_on(launcher.manifest_default(name) or "false") else STALE_OFF


def transcript_traces(settings: dict) -> bool:
    """The Full-transcript traces opt-in for the resolved plugin installation."""
    return switch_state(TRANSCRIPT_OPTION, installation(settings)[1]) == ON


def switch_word_on(value: object) -> bool:
    """A switch option's value (``CLAUDE_PLUGIN_OPTION_<NAME>``, in ``rules.SWITCH_ENV``) read as
    on exactly as ``rules.drop_project_env`` reads it: whitespace, every surrounding quote,
    whitespace again, then case. So a value the drop keeps from a repository's settings, because
    it reads as off there, is never read as on here."""
    return str(value).strip().strip("'\"").strip().lower() in rules.ON


def trace_hook_switched(before: dict, after: dict) -> None:
    """Traces go through the plugin's hook from now on (``after``) and did not before: only
    turns that start from now on may be sent. When the hook stops (``after`` not hook mode,
    ``before`` was), its stored batches and transcript state are deleted. Best effort: the hook
    itself also falls back to "from now on" and deletes on its next firing."""
    try:
        import forgebench_traces as hook  # same directory; imported late (it imports this module)
        if hook_traces(after) and not hook_traces(before):
            hook.bump_watermark()
        elif hook_traces(before) and not hook_traces(after):
            hook.close_machine()
    except Exception:  # noqa: BLE001 - never fails the command that changed the settings
        pass


def remove_env(env: dict) -> dict:
    out = {k: v for k, v in env.items()
           if k not in OTEL_ENV_KEYS and k not in (TRACE_BETA_KEY, TOOL_CONTENT_KEY)
           and not (k in CONTENT_ON and v == "1")}
    attrs = with_attr(with_attr(out.get(RESOURCE_KEY), IDENTITY_ATTR, None), DEVICE_ATTR, None)
    if attrs:
        out[RESOURCE_KEY] = attrs
    else:
        out.pop(RESOURCE_KEY, None)
    return out


def bearer(env: dict) -> str | None:
    header = env.get("OTEL_EXPORTER_OTLP_HEADERS")
    prefix = "Authorization=Bearer "
    return header[len(prefix):].strip() or None if isinstance(header, str) and header.startswith(prefix) else None


def our_helper(settings: dict) -> bool:
    command = settings.get(HELPER_SETTING)
    return isinstance(command, str) and HELPER_SOURCE.name in command


def cli_key(key: str) -> bool:
    """The forgebench CLI's own key (its credentials.json, or FORGEBENCH_API_KEY), the one
    `forgebench setup --capture otel` writes as a static header. The plugin signs in under its own
    device label, so a static header with any other key was written by an older plugin (0.3.1,
    before the headers helper). An exported key that was ignored still counts here. Where a
    project's settings replaced it, it can't be told whose key this is: it is left alone."""
    if CLI_ENV_KEY in rules.UNUSED or key in rules.IGNORED_KEYS or key == os.environ.get(CLI_ENV_KEY, "").strip():
        return True
    try:
        return key in read_json(state_dir() / "credentials.json").values()
    except Refused:
        return True  # unreadable: assume the CLI's and leave it alone


def cli_credential(url: str) -> str | None:
    """The key the forgebench CLI itself would use for exactly ``url``, as its ``load_token`` does:
    ``FORGEBENCH_API_KEY`` when set, else the ``credentials.json`` entry for this base URL (a key
    stored for another host is never offered here). A missing or unreadable file is None. The key
    is only read: nothing here writes, rotates or deletes the CLI's credentials."""
    from_env = os.environ.get(CLI_ENV_KEY, "").strip()
    if from_env and not rules.unscoped_cli_key(url, managed_paths()):
        return from_env
    try:
        stored = read_json(state_dir() / "credentials.json").get(url)
    except Refused:
        return None
    return stored.strip() or None if isinstance(stored, str) else None


def cli_reporting_key(url: str) -> tuple[str, dict] | None:
    """``(key, whoami)`` when the CLI is signed in to ``url`` with a key that can report this
    developer's own sessions (``reporting_key_ok``); None when there is no CLI key for this host,
    the host rejects it, or it cannot be checked, so the caller signs in as before."""
    key = cli_credential(url)
    if not key:
        return None
    try:
        who = whoami(url, key)
    except Refused:
        return None
    return (key, who) if reporting_key_ok(who) else None


def saved_telemetry(settings: dict) -> bool | None:
    """The Telemetry setting for this installation, as saved on disk."""
    value = installation(settings)[1].get("telemetry")
    return launcher.sync_enabled(value) if value is not None else None


def telemetry_switched_off(settings: dict) -> bool:
    return saved_telemetry(settings) is False


@contextlib.contextmanager
def settings_lock():
    """Serialises enable's last check and write with `switch off` saving the setting, so neither
    overwrites the other. POSIX ``flock``; elsewhere a no-op."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state_dir() / "otel-settings.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def helper_key_file() -> Path | None:
    """The key file the installed helper reads (recorded at enable)."""
    if rules.state_lost():
        return None  # the default directory's record may be another setup's
    try:
        config = read_json(state_dir() / HELPER_CONFIG)
        if not helper_matches(config):
            return None
        value = config.get("key_file")
    except Refused:
        return None
    return Path(value) if isinstance(value, str) and value else None


def current_key(settings: dict) -> str | None:
    """The reporting key in use: the static header, else the helper's key file."""
    key = bearer(env_of(settings))
    if key or not our_helper(settings):
        return key
    path = helper_key_file()
    try:
        return (path.read_text().strip() or None) if path else None
    except OSError:
        return None


def helper_settings_match(config: dict) -> bool:
    path = config.get("settings")
    return isinstance(path, str) and Path(path).resolve() == settings_path().resolve()


def helper_matches(config: dict, settings: dict | None = None) -> bool:
    """The shared helper record belongs to this Claude configuration and installation."""
    if not helper_settings_match(config) or config.get(rules.LEGACY_OWNER_UNRESOLVED):
        return False
    entry = config.get("plugin_entry")
    if entry is None:  # an older helper record has no installation identity
        document = read_json(settings_path()) if settings is None else settings
        try:
            entry, _ = rules.plugin_options(document, managed_paths())
        except rules.Held:
            return False
    return entry is None or entry == installation(settings)[0]


def exporter_helper_matches(settings: dict) -> bool:
    config = read_json(state_dir() / HELPER_CONFIG)
    return not config or helper_matches(config, settings)


def hold_ambiguous_legacy_helper(settings: dict) -> None:
    """Upgrade the old helper for a proven local exporter without assigning it an owner."""
    if (settings.get(HELPER_SETTING) != helper_command() or rules.state_lost()
            or exporter_status(env_of(settings)) != "ours" or not owned(env_of(settings))):
        return
    config_path = state_dir() / HELPER_CONFIG
    config = read_json(config_path)
    if config.get("plugin_entry") is not None or not helper_settings_match(config):
        return
    with settings_lock():
        settings = read_json(settings_path())
        config = read_json(config_path)
        if (settings.get(HELPER_SETTING) != helper_command() or not owned(env_of(settings))
                or not helper_settings_match(config) or config.get("plugin_entry") is not None
                or not isinstance(config.get("key_file"), str) or not config["key_file"]):
            return
        if not config.get(rules.LEGACY_OWNER_UNRESOLVED):
            try:
                ambiguous = len(rules.plugin_entries(settings, managed_paths())) > 1
            except rules.Held:
                return
            if not ambiguous:
                return
            write_json(config_path, {**config, rules.LEGACY_OWNER_UNRESOLVED: True})
        refresh_helper()
        raise Refused(LEGACY_HELPER_RECOVERY)


LEGACY_HELPER_RECOVERY = ("the legacy telemetry helper's installation is ambiguous; the helper is held. "
                          "Remove its otelHeadersHelper and ForgeBench telemetry settings from this "
                          "Claude profile's settings.json, restart Claude Code, and enable Telemetry "
                          "in the intended plugin installation")


def require_exporter_helper(settings: dict) -> None:
    """Refuse to change settings owned by an unknown or different installation."""
    config = read_json(state_dir() / HELPER_CONFIG)
    if config and not helper_matches(config, settings):
        if helper_settings_match(config) and config.get(rules.LEGACY_OWNER_UNRESOLVED):
            raise Refused(LEGACY_HELPER_RECOVERY)
        raise Refused("the telemetry helper belongs to a different or ambiguous plugin installation")


def install_helper(key: str, control: str, endpoint: str) -> None:
    """Key into the plugin data dir (0600); helper and its config into the state dir."""
    data = plugin_data()
    data.mkdir(parents=True, exist_ok=True)
    key_file = data / KEY_FILE
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(key + "\n")
    os.chmod(key_file, 0o600)
    refresh_helper()
    write_json(state_dir() / HELPER_CONFIG, {"settings": str(settings_path()), "key_file": str(key_file),
                                            "plugin_entry": installation()[0], "control": control,
                                            "endpoint": endpoint})


def refresh_helper() -> None:
    """Copy this version's helper into the state dir when it differs (plugin updates)."""
    target = helper_path()
    try:
        if target.read_bytes() == HELPER_SOURCE.read_bytes():
            return
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name("." + target.name + ".tmp")
    shutil.copyfile(HELPER_SOURCE, tmp)
    os.chmod(tmp, 0o700)
    os.replace(tmp, target)


def exporter_settings(settings: dict, url: str, key: str, email: str | None, device: str, traces: bool,
                      helper: bool, transcript: bool = False) -> dict:
    """Settings with Forgebench's exporter: the key via the helper, or (no helper) a static header.
    ``transcript``: traces through the plugin's hook instead of Claude Code's own export."""
    env = apply_env(env_of(settings), url, key, email, device, traces, transcript)
    out = dict(settings)
    if helper:
        env.pop("OTEL_EXPORTER_OTLP_HEADERS", None)
        out[HELPER_SETTING] = helper_command()
    elif our_helper(out):
        out.pop(HELPER_SETTING)
    out["env"] = env
    return out


def masked(value: str) -> str:
    return value[:12] + "…" if value.startswith("sk_") else value


# --------------------------------------------------------------------------- ownership


def signature(env: dict) -> str:
    """The CLI's ``_capture_otel_signature`` for Claude Code, byte for byte."""
    owned = {k: env.get(k) for k in (*OTEL_ENV_KEYS, RESOURCE_KEY, "OTEL_LOG_USER_PROMPTS", "OTEL_LOG_TOOL_DETAILS")}
    for key in (TRACE_BETA_KEY, TOOL_CONTENT_KEY):
        if key in env:
            owned[key] = env.get(key)
    return hashlib.sha256(json.dumps(owned, sort_keys=True).encode()).hexdigest()


def owned(env: dict) -> bool:
    """A Forgebench exporter is ours to change only when the CLI or this helper
    recorded it (same digest). Anything else was hand-edited or predates the record."""
    recorded = read_json(state_dir() / "config.json").get(OWNED_KEY)
    expected = recorded.get(SOURCE) if isinstance(recorded, dict) else None
    return expected is not None and expected == signature(env)


def record(env: dict | None) -> None:
    path = state_dir() / "config.json"
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with rules.config_lock(state_dir()):  # the CLI saves its own keys in this file
        config = read_json(path)
        signatures = dict(config.get(OWNED_KEY) or {}) if isinstance(config.get(OWNED_KEY), dict) else {}
        if env is None:
            signatures.pop(SOURCE, None)
        else:
            signatures[SOURCE] = signature(env)
        if signatures:
            config[OWNED_KEY] = signatures
        else:
            config.pop(OWNED_KEY, None)
        write_json(path, config)


# --------------------------------------------------------------------------- server


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib repeats the Authorization header to wherever a redirect points: never follow one."""

    def redirect_request(self, *_args):
        return None


def http(url: str, method: str = "GET", body: dict | None = None, token: str | None = None,
         timeout: float = 15) -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    parts = urllib.parse.urlsplit(url)
    if "@" in parts.netloc:  # urllib would repeat it in its own error
        raise ValueError("it has a user name or password in it, which can't be used")
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    handlers = [urllib.request.HTTPSHandler(context=forgebench_tls.context())] if url.startswith("https:") else []
    if parts.hostname in rules.LOOPBACK:  # a proxy, which a repository can name, would read the key on http
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(_NoRedirect, *handlers)
    with opener.open(request, timeout=timeout) as response:  # noqa: S310 - checked URL
        value = json.loads(response.read(256 * 1024) or b"{}")
    return value if isinstance(value, dict) else {}


def whoami(url: str, key: str) -> dict | None:
    try:
        return http(f"{url}/v1/auth/whoami", token=key)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None
        raise Refused(f"{rules.shown(url)} answered HTTP {exc.code} to the sign-in check") from None
    except (OSError, ValueError) as exc:
        raise Refused(f"could not reach {rules.shown(url)}: {exc}") from None


def reporting_key_ok(who: dict | None) -> bool:
    scopes = set((who or {}).get("scopes") or [])
    return bool(who and who.get("email") and "sessions:write" in scopes and "telemetry:ingest" not in scopes)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_in(url: str, echo=print) -> str:
    """The CLI's browser sign-in (loopback + PKCE), under this plugin's device label.

    The workspace is chosen in the browser. The key arrives only in the exchange
    response body; it is never printed, logged or put in a URL."""
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    result: dict = {}

    import forgebench_login_page as page  # the CLI's themed landing page; loaded only here

    class Handler(BaseHTTPRequestHandler):
        """The loopback callback, answered with the same screens as ``forgebench login``:
        a themed success or error page on /callback, 404 for anything else (a stray
        favicon request must not end the wait)."""

        def do_GET(self):  # noqa: N802 - http.server API
            parts = urllib.parse.urlsplit(self.path)
            if parts.path != "/callback":
                self.send_error(404)
                return
            query = urllib.parse.parse_qs(parts.query)
            error = (query.get("error") or [None])[0]
            if error:
                result["error"] = error
                self._respond(page.themed_page(
                    title="Sign-in failed", kind="error",
                    message=html.escape(error) + ". Return to Claude Code and run the command again."))
                return
            code = (query.get("code") or [None])[0]
            if not code:
                self.send_error(400, "missing code")
                return
            result["code"] = code
            self._respond(page.themed_page(
                title="You're signed in", kind="success",
                message="Return to Claude Code: it says there when telemetry is set up. You can close this tab."))

        def _respond(self, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    try:
        params = {"redirect": f"http://127.0.0.1:{server.server_address[1]}/callback", "cli_challenge": challenge}
        login = f"{url}/v1/auth/oidc/login?{urllib.parse.urlencode(params)}"
        echo(f"Opening your browser to sign in to Forgebench and choose a workspace:\n  {login}")
        echo("If the browser cannot reach this machine (SSH, a container or a remote dev box), it ends on a\n"
             f"'can't connect' page at http://127.0.0.1:{server.server_address[1]}/callback?... Copy that whole\n"
             "address and pass it to `finish-sign-in` on this machine while this command waits.")
        sys.stdout.flush()  # under Claude Code stdout is a file: the link must not wait for exit
        try:
            opened = bool(webbrowser.open(login))
        except Exception:  # noqa: BLE001 - the URL above is the fallback
            opened = False
        echo(BROWSER_OPENED if opened else BROWSER_NOT_OPENED)
        sys.stdout.flush()
        deadline = time.monotonic() + LOGIN_TIMEOUT
        while "code" not in result and "error" not in result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "error" in result:
        raise Refused(f"the browser sign-in failed ({result['error']}); nothing was changed")
    if "code" not in result:
        unused = (f". {CLI_ENV_KEY} is set only in the environment, so it was not used: to set up without a browser, "
                  "put it in the env of your own ~/.claude/settings.json" if CLI_ENV_KEY in rules.EXPORTED else "")
        raise Refused(f"the browser sign-in did not finish within 5 minutes; nothing was changed{unused}")
    label = (socket.gethostname() or "device")[:40] + DEVICE_LABEL_SUFFIX
    try:
        answer = http(f"{url}/v1/auth/cli/exchange", "POST",
                      {"code": result["code"], "verifier": verifier, "hostname": label})
    except urllib.error.HTTPError as exc:
        raise Refused(f"the sign-in was refused (HTTP {exc.code}); run the command again") from None
    key = answer.get("api_key")
    if not isinstance(key, str) or not key:
        raise Refused("the sign-in returned no reporting key")
    return key


def capture_policy(url: str, key: str, mode: str, device: str, transcript: bool = False) -> tuple[int, dict]:
    """Ask the server for ``mode`` on this device, as ``forgebench setup --capture`` does.
    Returns (revision, envelope); refuses when workspace policy overrides it.
    ``transcript``: the plugin's Full-transcript traces opt-in, the person's consent for hook
    turns (Samar Verma, FB-2166, 2026-12-24). Sent only when true: an older server forbids
    unknown keys (422), so with it off the request is the same as before. Missing in the answer
    counts as false."""
    base = f"{url}/v1/sessions/capture-policy"
    query = urllib.parse.urlencode({"source": SOURCE, "device_id": device})
    try:
        before = http(f"{base}?{query}", token=key)
        effective = before.get("effective") or {}
        if (effective.get("mode") == mode and (effective.get("transcript") is True) == transcript
                and isinstance(effective.get("revision"), int)):
            return effective["revision"], before
        changed = http(f"{base}?{query}", "PATCH", {
            "expected_revision": before.get("revision", 0), "scope": "me", "source": SOURCE,
            "device_id": device, "mode": mode, **({"transcript": True} if transcript else {})}, token=key)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return 0, {}  # an older server without capture policy
        if exc.code == 422 and transcript:
            raise Refused("this server doesn't support transcript traces yet; nothing was changed") from None
        raise Refused(f"the capture policy was not changed (HTTP {exc.code})") from None
    except (OSError, ValueError) as exc:
        raise Refused(f"could not reach {rules.shown(url)}: {exc}") from None
    applied = changed.get("effective") or {}
    if applied.get("mode") != mode or (applied.get("transcript") is True) != transcript:
        ack(url, key, changed.get("revision") or 0, mode, device, "conflict", transcript)
        raise Refused("your workspace's capture policy overrides this choice; nothing was changed locally")
    return changed["revision"], before


def transcript_arg(on: bool) -> dict:
    """``capture_policy``'s ``transcript`` argument, given only when true: with it off the call
    is the four-argument one it always was."""
    return {"transcript": True} if on else {}


def ack(url: str, key: str, revision: int, mode: str, device: str, status: str, transcript: bool = False) -> None:
    if not revision:
        return
    try:
        http(f"{url}/v1/sessions/capture-policy/ack", "POST", {
            "revision": revision, "source": SOURCE, "device_id": device, "mode": mode, "status": status,
            **({"transcript": True} if transcript else {})}, token=key)
    except (OSError, ValueError):
        pass  # the server re-asks on the next change; the local result stands


def received(url: str, key: str | None) -> dict:
    if not key:
        return {}
    try:
        return http(f"{url}/v1/sessions/usage/telemetry/status", token=key)
    except (OSError, ValueError):
        return {}


# --------------------------------------------------------------------------- plan


def fields_sent(traces: bool, transcript: bool) -> tuple[str, ...]:
    if not traces:
        return FIELDS_SENT[::2]
    return (FIELDS_SENT[0], TRANSCRIPT_FIELDS, FIELDS_SENT[2]) if transcript else FIELDS_SENT


def plan_code(url: str, traces: bool, path: Path, target: str | None = None, transcript: bool = False) -> str:
    """The confirmation code for what ``plan`` showed. The review covers where data goes
    (``target``, when it differs from ``url``). Full-transcript traces send more, so the code
    changes with that setting (only when traces are on; unchanged otherwise)."""
    split = [target] if target and target != url else []  # the review covers where data goes
    parts = [url, traces, str(path), OTEL_ENV_KEYS, sorted(CONTENT_ON), *split]
    if traces and transcript:
        parts.append(TRANSCRIPT_OPTION)
    raw = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:8]


def plan_file() -> Path:
    return state_dir() / "otel-plan.json"


def save_plan(code: str) -> None:
    write_json(plan_file(), {"code": code, "at": time.time()})


def check_plan(code: str | None, expected: str) -> None:
    saved = read_json(plan_file())
    if not code or code != expected or saved.get("code") != expected or time.time() - float(saved.get("at") or 0) > PLAN_TTL:
        raise Refused("run `plan` first and review the fields; then pass its confirmation code to `enable`")


# --------------------------------------------------------------------------- commands


def configured(key: str) -> str | None:
    """A hook option, this installation's saved value, or its edition default."""
    return launcher.option(key, installation()[1])


def configured_url() -> str | None:
    return configured("forgebench_url")


def resolve_url(value: str | None) -> str:
    """The control plane: sign-in, the capture policy and status (FB-2191)."""
    paths = managed_paths()
    entry, options = installation()
    value = value or launcher.option("forgebench_url", options) or ""
    # Where an environment-only address was ignored and no option names another: the saved sign-in.
    if (rules.EXPORTED & {"FORGEBENCH_URL", "FORGEBENCH_MCP_URL"} and rules.saved_address()
            and launcher.unquote(value).rstrip("/") in ("", launcher.PRODUCTION_URL)):
        value = rules.saved_address()
    pinned_control = rules.pin(paths)[0]
    if pinned_control and launcher.unquote(value).rstrip("/") in ("", launcher.PRODUCTION_URL):
        value = pinned_control
    url = launcher.sync_url(value, os.environ.get(launcher.MCP_URL_ENV, ""))
    if not url:
        raise Refused("the Forgebench URL must be https (http only for localhost); set the plugin's forgebench_url")
    if why := rules.address_lost(url, plugin_entry=entry):
        raise Refused(f"{why}; nothing was sent")
    control = rules.control_of(url, paths)
    try:
        rules.check_control_scope(control, entry, options, paths)
    except rules.Held as exc:
        raise Refused(str(exc)) from None
    return control


def data_address(control: str) -> tuple[str, str]:
    """``(address, source)`` telemetry goes to; refused while that is unknown."""
    try:
        return rules.destination(control, rules.scoped_plane(control, installation()[1]), managed_paths())
    except rules.Held as exc:
        raise Refused(f"{exc}; nothing was sent") from None


def check_workspace(control: str, who: dict) -> str:
    """The data address, once the control plane's answer about this key agrees with it. The key
    and the prompts must never reach us, or another workspace's plane, while a plane is in use."""
    target, source = data_address(control)
    if who.get("own_data_plane") is True:  # the address asked is itself a deployment
        return target
    record = rules.profile(control)
    state = rules.state_of(record)
    owner, tenant = (record or {}).get("tenant_id"), who.get("tenant_id")
    if source != "admin" and state not in (None, "none") and owner and tenant and owner != tenant:
        raise Refused("this sign-in belongs to a different workspace than the one this machine's "
                      "deployment was set up for; nothing was changed")
    split = rules.canonical(target) != rules.canonical(control)
    if "data_plane" not in who:
        # A server from before planes has neither field. With one, the lookup failed.
        if "own_data_plane" in who and source in ("none", "saved") and state not in ("confirmed", "none"):
            raise Refused("ForgeBench could not say whether your workspace has its own deployment; "
                          "nothing was changed. Try again in a moment")
        return target
    info = who["data_plane"]
    if info is None:
        if split:
            raise Refused(f"ForgeBench lists no deployment for this workspace, but this machine is set to "
                          f"{target}; nothing was changed")
        return target
    offered = rules.origin(info.get("origin")) if isinstance(info, dict) else None
    login = f"`forgebench login --url {control}`"
    if not split:
        raise Refused("your workspace's data goes to its own ForgeBench deployment"
                      f"{f' ({offered})' if offered else ''}, which this machine has not confirmed; nothing "
                      f"was changed. Run {login}, or set the plugin's data_plane_url")
    if offered is None and source != "admin":
        raise Refused(f"ForgeBench lists no usable address for your deployment; nothing was changed. Run {login}")
    if offered and rules.canonical(offered) != rules.canonical(target):
        raise Refused(f"ForgeBench lists this workspace's deployment as {offered}, not {target}; nothing "
                      f"was changed. Run {login}")
    return target


def endpoint_base(env: dict) -> str:
    return env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/").removesuffix(OTEL_SUFFIX)


def export_control(settings: dict) -> str:
    """The control plane of the configured exporter."""
    base = endpoint_base(env_of(settings))
    if our_helper(settings):
        try:
            recorded = read_json(state_dir() / HELPER_CONFIG).get("control")
        except Refused:
            recorded = None
        if recorded:
            return recorded
    control = rules.control_of(base, managed_paths())
    if control != base:
        return control
    try:  # a plane named only by the option: its control plane is the configured one
        named = resolve_url(None)
        if named != base and rules.canonical(data_address(named)[0]) == rules.canonical(base):
            return named
    except Refused:
        pass
    return base


def static_exporter_matches(settings: dict) -> bool:
    """A static exporter has no installation record. With multiple installations its
    control address must identify this installation before it may send or be changed."""
    try:
        paths = managed_paths()
        entries = rules.plugin_entries(settings, paths)
        if len(entries) < 2:
            return True
        control = export_control(settings)
        entry, options = installation(settings)
        saved = options.get("forgebench_url")
        if not saved or not rules.same(control, resolve_url(saved)) or not rules.same(control, resolve_url(None)):
            return False
        for name, other_options in entries.items():
            if name == entry:
                continue
            other = other_options.get("forgebench_url")
            if not other:
                return False
            url = launcher.sync_url(launcher.with_pinned_control(other), os.environ.get(launcher.MCP_URL_ENV, ""))
            if not url or rules.same(control, rules.control_of(url, paths)):
                return False
        return True
    except (rules.Held, Refused):
        return False


def exporter_moved(settings: dict) -> tuple[str | None, str] | None:
    """None while the exporter points where this workspace's data goes. Else
    ``(new address, why)``, the address None while it is unknown."""
    base = endpoint_base(env_of(settings))
    try:
        control = export_control(settings)
        plane = rules.scoped_plane(control, installation(settings)[1])
        target, _ = rules.destination(control, plane, managed_paths())
    except (rules.Held, Refused) as exc:
        return None, str(exc)
    if rules.canonical(target) == rules.canonical(base):
        return None
    return target, f"this workspace's data now goes to {rules.shown(target)}, not {rules.shown(base)}"


def static_warning(settings: dict, moved: tuple[str | None, str]) -> str:
    """An exporter with its key in settings.json (``forgebench setup``, or plugin 0.3.1) has no
    helper to withhold it, so it is not held: it keeps sending until something moves it."""
    env = env_of(settings)
    key = bearer(env)
    if rules.state_lost():  # no setup record to go by: ``moved`` says what to do
        return f"Claude Code still sends telemetry to {rules.shown(endpoint_base(env))}: {moved[1]}."
    if key and cli_key(key):
        fix = f"run `forgebench setup --tool claude_code --capture both --url {rules.shown(export_control(settings))}`"
    elif owned(env):
        fix = "run /forgebench:telemetry off, then on"
    else:  # nothing here removes an exporter no setup recorded
        fix = f"remove it from {settings_path()} by hand, then run /forgebench:telemetry on"
    return f"Claude Code still sends telemetry to {rules.shown(endpoint_base(env))}: {moved[1]}. To move it, {fix}."


def repoint(settings: dict) -> str:
    """Move the plugin's own exporter to the address the workspace's data goes to now. Traces,
    attributes and every other setting stay as they are."""
    control = export_control(settings)
    key = current_key(settings)
    who = whoami(control, key)
    if not reporting_key_ok(who):
        raise Refused("the reporting key was not accepted; run /forgebench:telemetry off, then on")
    target = check_workspace(control, who)
    path = settings_path()
    with settings_lock():
        settings = fresh_settings(path)
        env = {**env_of(settings), "OTEL_EXPORTER_OTLP_ENDPOINT": target + OTEL_SUFFIX}
        install_helper(key, control, target)
        write_json(path, {**settings, "env": env})
        record(env)
    return f"forgebench: telemetry now goes to {_host(target)}. Restart Claude Code to apply."


def preflight(settings: dict) -> None:
    env = env_of(settings)
    managed = managed_telemetry()
    if managed:
        raise Refused("your organisation's managed settings already configure Claude Code telemetry ("
                      + ", ".join(managed) + "); they take precedence, so nothing was changed")
    status = exporter_status(env)
    if status == "other":
        raise Refused(f"Claude Code already exports telemetry to {rules.shown(env.get('OTEL_EXPORTER_OTLP_ENDPOINT'))}; "
                      "that exporter was left untouched. Remove it first to send telemetry to Forgebench.")
    if status == "ours" and not owned(env):
        raise Refused("the Forgebench exporter in your Claude Code settings was changed outside setup; "
                      "it was left untouched. Re-run `forgebench setup`, or remove it from settings.json by hand.")
    if our_helper(settings) and not rules.state_lost():
        require_exporter_helper(settings)
    if status == "ours" and not our_helper(settings) and not static_exporter_matches(settings):
        raise Refused("the static exporter belongs to another plugin installation or its owner is unknown")
    if HELPER_SETTING in settings and not our_helper(settings):
        raise Refused(f"your Claude Code settings already set {HELPER_SETTING} "
                      f"({settings.get(HELPER_SETTING)}); it was left untouched")


def cmd_status(args) -> int:
    try:
        url = resolve_url(args.url)
    except Refused as exc:
        if not rules.LOST:
            raise
        url = None  # held: report what is configured, ask nobody
        print(f"Held: {exc}")
    settings = read_json(settings_path())
    env = env_of(settings)
    status = exporter_status(env)
    print(f"Settings: {settings_path()}")
    if status == "absent":
        print("Configured: no (Claude Code is not exporting telemetry)")
    elif status == "other":
        print(f"Configured: another exporter ({rules.shown(env.get('OTEL_EXPORTER_OTLP_ENDPOINT'))}), not Forgebench")
    else:
        if hook_traces(env):
            traces = ("on (full transcript, sent by the plugin's hook)" if transcript_traces(settings)
                      else "held (Full-transcript traces is off)")
        else:
            traces = "on" if traces_on(env) else "off"
        print(f"Configured: yes, to {rules.shown(env.get('OTEL_EXPORTER_OTLP_ENDPOINT'))}; usage on, traces "
              + traces + ". Applies to Claude Code sessions started after the change.")
    if status == "ours" and (moved := exporter_moved(settings)):
        print(f"Held: {moved[1]}" if our_helper(settings) else f"Warning: {static_warning(settings, moved)}")
    managed = managed_telemetry()
    if managed:
        print("Managed settings set telemetry and win over these: " + ", ".join(managed))
    if status == "ours" and our_helper(settings) and not rules.state_lost():
        print("Key: held by the forgebench plugin (" + ("present" if current_key(settings) else
              "missing: turn Telemetry off and on, or run /forgebench:telemetry on") + ")")
    report = (received(url, current_key(settings))
              if status == "ours" and url and rules.same(url, export_control(settings)) else {})
    if not report:
        print("Received by Forgebench: unknown (not configured, or the server could not be asked)")
    else:
        last = report.get("last_received_at")
        print("Received by Forgebench: usage " + (f"last at {last}" if last else "nothing yet in the last 30 days"))
        if "traces_last_received_at" in report:
            spans = report.get("traces_last_received_at")
            print("Received by Forgebench: traces " + (f"last at {spans}" if spans else "nothing yet"))
        else:
            print("Received by Forgebench: traces not reported by this server; open Observability → Tracing")
    for line in filter(None, warnings()):
        print(line)
    return 0


def cmd_plan(args) -> int:
    url = resolve_url(args.url)
    target, _ = data_address(url)
    settings = read_json(settings_path())
    env = env_of(settings)
    preflight(settings)
    traces = args.traces != "off"
    transcript = transcript_traces(settings)
    helper = helper_mode()
    preview = env_of(exporter_settings(settings, target, "sk_…(after sign-in)", "<your email>", "<this device>",
                                       traces, helper, transcript))
    changed = {k: v for k, v in preview.items() if env.get(k) != v}
    removed = [k for k in env if k not in preview]
    print(f"Will update {settings_path()} (other settings are kept):")
    for key in sorted(changed):
        print(f"  set    {key}={masked(changed[key]) if 'HEADERS' not in key else 'Authorization=Bearer sk_…'}")
    for key in removed:
        print(f"  remove {key}")
    if helper:
        print(f"  set    {HELPER_SETTING}={helper_command()} (the key stays in the plugin's data folder)")
    print(f"Telemetry goes to {target}{OTEL_SUFFIX}. What Claude Code will send:")
    for line in fields_sent(traces, transcript):
        print(f"  - {line}")
    if target != url:
        print(f"Sign-in and settings stay with {url}.")
    code = plan_code(url, traces, settings_path(), target, transcript)
    save_plan(code)
    print(f"Confirmation code: {code} (valid 15 minutes). Restart Claude Code after enabling.")
    return 0


def with_saved_url(settings: dict, url: str | None) -> dict:
    """Save a URL the user named at `enable` as the plugin's ``forgebench_url``, so session sync
    follows the same deployment as telemetry (it is not an install question any more)."""
    if not url:
        return settings
    configs = dict(settings.get("pluginConfigs") or {})
    name, _ = installation(settings)
    entry = dict(configs.get(name) or {})
    entry["options"] = {**(entry.get("options") or {}), "forgebench_url": url}
    configs[name] = entry
    return {**settings, "pluginConfigs": configs}


def fresh_settings(path: Path, *, transcript: bool | None = None) -> dict:
    """Re-read consent before enable requests a capture policy or applies it locally."""
    settings = read_json(path)
    if telemetry_switched_off(settings):
        raise StayedOff("Telemetry was turned off in the plugin settings, so it stays off; nothing was changed")
    if transcript is not None and transcript_traces(settings) != transcript:
        raise StayedOff("Full-transcript traces changed while enabling; review a new telemetry plan")
    preflight(settings)
    return settings


def cmd_enable(args) -> int:
    url = resolve_url(args.url or getattr(args, "address", None))  # only a --url is saved as the option
    target, _ = data_address(url)
    path = settings_path()
    settings = read_json(path)
    env = env_of(settings)
    preflight(settings)
    traces = args.traces != "off"
    transcript = transcript_traces(settings)
    check_plan(args.confirm, plan_code(url, traces, path, target, transcript))
    helper = helper_mode()
    key = current_key(settings) if exporter_status(env) == "ours" and rules.same(export_control(settings), url) else None
    if not key and helper:  # a key kept from an earlier sign-in (plugin disabled, then enabled again)
        try:
            config = read_json(state_dir() / HELPER_CONFIG)
            path_for_key = helper_key_file()
            if path_for_key == plugin_data() / KEY_FILE and rules.same(config.get("control"), url):
                key = path_for_key.read_text().strip() or None
        except (OSError, Refused):
            key = None
    who = whoami(url, key) if key else None
    from_cli = reporting_key_ok(who) and key_source() == FROM_CLI  # a kept key keeps its origin
    if not reporting_key_ok(who):
        # The CLI may already be signed in to this host: reuse that key instead of a second browser
        # sign-in. The copy goes to the plugin's data folder, so it needs helper mode (a static
        # header in settings.json would pass for the CLI's own setup).
        reused = cli_reporting_key(url) if helper else None
        if reused:
            (key, who), from_cli = reused, True
            print(CLI_KEY_NOTE)
        else:
            from_cli = False
            key = sign_in(url)
            who = whoami(url, key)
            if not reporting_key_ok(who):
                raise Refused("this sign-in cannot report your own sessions (it needs a developer account); nothing was changed")
    target = check_workspace(url, who)
    settings = fresh_settings(path, transcript=transcript if traces else None)
    device = device_id()
    previous, previous_transcript = None, False
    try:
        before = http(f"{url}/v1/sessions/capture-policy?" + urllib.parse.urlencode(
            {"source": SOURCE, "device_id": device}), token=key)
        previous = (before.get("effective") or {}).get("mode")
        previous_transcript = (before.get("effective") or {}).get("transcript") is True
    except (OSError, ValueError):
        pass
    mode = "both" if previous in ("local", "both") else "otel"  # keep local sync where it already runs
    hook = traces and transcript  # the trace hook sends only with traces on
    revision, _ = capture_policy(url, key, mode, device, **transcript_arg(hook))
    if hook and not revision:  # no capture policy there (404): nothing holds the consent, as `traces on`
        raise Refused(f"{UNSUPPORTED}; nothing was changed")
    try:
        with settings_lock():  # `switch off` saves under it: no lost update between check and write
            settings = fresh_settings(path, transcript=transcript if traces else None)
            if helper:
                install_helper(key, url, target)
            new_settings = exporter_settings(settings, target, key, who.get("email"), device, traces, helper,
                                             transcript)
            write_json(path, with_saved_url(new_settings, args.url and url))
            record(new_settings["env"])
            trace_hook_switched(env_of(settings), new_settings["env"])
    except StayedOff:
        ack(url, key, revision, mode, device, "error", hook)
        if revision and (previous != mode or previous_transcript != hook):  # the off landed after the change: undo it
            back = previous or "off"
            back_transcript = previous_transcript and back in ("otel", "both")
            try:
                undo, _ = capture_policy(url, key, back, device, **transcript_arg(back_transcript))
                ack(url, key, undo, back, device, "applied", back_transcript)
                if undo:
                    note_transcript(url, device, back_transcript)
            except Refused:
                pass
        raise
    except (OSError, Refused):
        ack(url, key, revision, mode, device, "error", hook)
        raise
    ack(url, key, revision, mode, device, "applied", hook)
    if revision:  # what the server holds now: the session start compares the setting with it
        note_transcript(url, device, hook)
    plan_file().unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # only the status line reads it: never fail a finished enable
        write_json(status_file(), {"workspace": who.get("slug") or None, **({KEY_SOURCE: FROM_CLI} if from_cli else {})})
    what = (" and full-transcript traces (sent by the plugin's hook)" if traces and transcript
            else " and traces" if traces else "")
    print(f"{CONFIGURED} usage{what} to {target} as {who.get('email')}.")
    print("Restart Claude Code, send one prompt, then run `status` to see whether Forgebench received it.")
    return 0


def cmd_traces(args) -> int:
    if why := rules.state_lost():  # it would point the helper setting at another state directory
        raise Refused(f"{why}; nothing was changed")
    path = settings_path()
    settings = read_json(path)
    env = env_of(settings)
    if exporter_status(env) != "ours":
        raise Refused("Forgebench telemetry is not set up here; run `plan` and `enable` first")
    preflight(settings)
    base = endpoint_base(env)
    on = args.state == "on"
    transcript = transcript_traces(settings)
    if on:  # turning content on is a consent step: same review as enable
        if moved := exporter_moved(settings):
            raise Refused(f"{moved[1]}; run /forgebench:telemetry off, then on" if our_helper(settings)
                          else static_warning(settings, moved))
        check_plan(args.confirm, plan_code(export_control(settings), True, path, base, transcript))
    hook = on and transcript  # the trace hook sends only with traces on
    ours = transcript_ours(settings)
    if hook and ours and transcript_sync_needed(settings, True, hook_traces(env)):
        sync_transcript(settings, True)  # consent on the server first: refused, nothing is written
    attrs = env.get(RESOURCE_KEY) or ""
    email = next((urllib.parse.unquote(p.split("=", 1)[1]) for p in attrs.split(",")
                  if p.split("=", 1)[0].strip() == IDENTITY_ATTR), None)
    new_settings = exporter_settings(settings, base, current_key(settings) or "", email, device_id(), on,
                                     our_helper(settings), transcript)
    write_json(path, new_settings)
    record(new_settings["env"])
    trace_hook_switched(env, new_settings["env"])
    print("Traces " + ("on" if on else "off: usage reporting continues") + ". Restart Claude Code to apply.")
    if not hook and ours and transcript_sync_needed(settings, False, hook_traces(env)):
        try:  # hook mode is already off here; the server is told after
            sync_transcript(settings, False)
        except Refused as exc:
            note_transcript_failed(False, reason(exc))
            print(f"Warning: the server was not told that Full-transcript traces are off: {reason(exc)}. "
                  "It is tried again at the next session start.")
    return 0


def cmd_disable(args) -> int:
    path = settings_path()
    settings = read_json(path)
    env = env_of(settings)
    status = exporter_status(env)
    if status == "absent":
        print("Nothing to disable: Claude Code is not exporting telemetry to Forgebench.")
        return 0
    if status == "other":
        raise Refused("the configured exporter is not Forgebench's; it was left untouched")
    lost = rules.state_lost()  # no setup record to go by: the helper setting still says it is ours
    if our_helper(settings) and not lost:
        require_exporter_helper(settings)
    if not our_helper(settings):
        if lost:
            raise Refused(f"{lost}; nothing was changed")
        if not static_exporter_matches(settings):
            raise Refused("the static exporter belongs to another plugin installation or its owner is unknown")
    if not lost and not owned(env):
        raise Refused("the Forgebench exporter was changed outside setup; remove it from settings.json by hand")
    url = export_control(settings)  # the capture policy lives on the control plane
    key = current_key(settings)
    new_settings = {**settings, "env": remove_env(env)}
    if not new_settings["env"]:
        new_settings.pop("env")
    if our_helper(new_settings):
        new_settings.pop(HELPER_SETTING)
    write_json(path, new_settings)
    if not lost:  # the default directory's record may be another setup's
        record(None)
        status_file().unlink(missing_ok=True)
    trace_hook_switched(env, new_settings.get("env") or {})  # opt-out: the hook's stored data goes
    if key:  # the server stops expecting OTel from this device: both -> local, otel -> off
        unread, current = True, None
        for _ in range(2):  # one retry: a mode written blind could stop a local device's sync
            try:
                current = (http(f"{url}/v1/sessions/capture-policy?" + urllib.parse.urlencode(
                    {"source": SOURCE, "device_id": device_id()}), token=key).get("effective") or {}).get("mode")
                unread = False
                break
            except (OSError, ValueError):
                continue
        if unread:
            # Not knowing the mode, no change (FB-2429 review): "off" written blind would also
            # stop a local device's session sync. The server keeps expecting OTel that no
            # longer comes, which stores nothing.
            print("Local settings removed; the server's capture mode was not changed: it could not be read. "
                  "Change this device's capture mode in the console if needed.")
        elif current in ("local", "off"):
            # No OTel from this device already: local keeps its session sync, which turning
            # telemetry off is not about (FB-2429). Neither mode holds the transcript flag:
            # the control plane refuses it with them, and a PATCH without it stores false.
            note_transcript(url, device_id(), False)
        else:
            target = "local" if current == "both" else "off"
            try:
                revision, _ = capture_policy(url, key, target, device_id())
                ack(url, key, revision, target, device_id(), "applied")
                if revision:
                    note_transcript(url, device_id(), False)
            except Refused as exc:
                print(f"Local settings removed; the server's capture mode was not changed: {exc}")
    data_dir = plugin_data()
    key_file = helper_key_file() or (data_dir / KEY_FILE if lost and data_dir else None)
    if key_file:  # signed out: the next `on` signs in again
        key_file.unlink(missing_ok=True)
    print("Disabled: Claude Code no longer exports telemetry to Forgebench. Restart Claude Code to apply.")
    return 0


def signin_state_file() -> Path:
    return state_dir() / "otel-signin.json"


def _alive(pid) -> bool:
    if os.name != "posix":  # os.kill(pid, 0) terminates the process on Windows
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def sign_in_running() -> bool:
    try:
        current = json.loads(signin_state_file().read_text())
    except (OSError, ValueError):
        return False
    return time.time() - float(current.get("at") or 0) < LOGIN_TIMEOUT and _alive(current.get("pid"))


def _is_sign_in(pid: int, nonce: str) -> bool:
    """The pid is still the background-enable we started (its argv carries the state file's
    nonce), not a pid reused after a SIGKILL, OOM or reboot."""
    command = _command_line(pid)
    return "background-enable" in command and f"--nonce {nonce}" in command


def _command_line(pid: int) -> str:
    """The process's full argv as one string. /proc first (Linux): ``ps`` may truncate a long
    command line or not exist on a minimal image, which would hide the nonce. ``ps -ww`` elsewhere."""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def cancel_sign_in() -> None:
    """Best effort: off stops a sign-in still waiting in the background, so its loopback listener
    closes and no key is exchanged, and waits (briefly) for it to exit. The real guard is enable's
    re-check of the setting (``fresh_settings``) after the wait."""
    try:
        current = json.loads(signin_state_file().read_text())
        pid, nonce = int(current.get("pid")), str(current.get("nonce") or "")
    except (OSError, ValueError, TypeError, AttributeError):
        return
    if nonce and pid != os.getpid() and sign_in_running() and _is_sign_in(pid, nonce):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 2
        while _alive(pid) and _is_sign_in(pid, nonce) and time.monotonic() < deadline:
            time.sleep(0.05)
    signin_state_file().unlink(missing_ok=True)  # SIGTERM skips background-enable's own clean-up


def start_background_sign_in(wait: float = 5.0) -> str:
    """Start `background-enable` detached (one at a time) and return the message for the user,
    with the sign-in link. Deterministic: the hook does this, not the model."""
    script = Path(__file__).absolute()
    if os.name != "posix":
        return ("forgebench: Telemetry is on in the plugin settings but not set up yet. "
                "Run: /forgebench:telemetry on")
    log = state_dir() / "otel-signin.log"
    running = sign_in_running()
    proc = None
    if not running:
        try:  # what is held already is said now, not after waiting on a sign-in that cannot work
            url = resolve_url(None)
            data_address(url)
        except Refused as exc:
            return f"forgebench: Telemetry is on in the plugin settings but not set up: {exc}."
        state_dir().mkdir(parents=True, exist_ok=True)
        signin_result_file().unlink(missing_ok=True)
        nonce = secrets.token_hex(8)  # lets `off` tell this process from a reused pid
        with open(log, "w") as out:
            proc = subprocess.Popen([sys.executable, str(script), "background-enable", "--nonce", nonce,
                                     *address_args(url), *data_args()],
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
        write_json(signin_state_file(), {"pid": proc.pid, "at": time.time(), "nonce": nonce})
    link, text, gone = None, "", False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and not gone:
        gone = proc is not None and proc.poll() is not None  # before the read: it wrote all it will
        try:
            text = log.read_text()
        except OSError:
            text = ""
        link = next((w for w in text.split() if "/v1/auth/oidc/login?" in w), None)
        if link and (BROWSER_OPENED in text or BROWSER_NOT_OPENED in text):
            break
        if CONFIGURED in text and CLI_KEY_NOTE in text:  # the CLI's sign-in was reused
            return "forgebench: Telemetry is on with your forgebench CLI sign-in; it starts with your next Claude Code session."
        if CONFIGURED in text:  # a saved sign-in was still valid: no browser needed
            return "forgebench: Telemetry is on again with your saved sign-in; it starts with your next Claude Code session."
        if not gone:
            time.sleep(0.1)
    opened = BROWSER_OPENED in text and not running  # a sign-in already waiting opened its tab earlier
    if not link:
        if gone and (message := take_result()):
            return message
        return f"forgebench: Telemetry is on; sign-in is starting. If no browser opens, see {log}."
    unused = next((line for line in text.splitlines() if f"{CLI_ENV_KEY} not used" in line), None)
    if unused and CLI_ENV_KEY not in rules.EXPORTED:  # only the background command ignored it: nobody was told
        return f"{sign_in_card(link, opened)}{unused}"
    return sign_in_card(link, opened)


def address_args(url: str) -> list[str]:
    """The last sign-in's address, for a background command: it stands in for an exported one that
    was ignored here, and that command, which never sees the exported one, would go to the hosted
    ForgeBench instead."""
    return ["--url", url] if rules.EXPORTED & {"FORGEBENCH_URL", "FORGEBENCH_MCP_URL"} else []


def data_args() -> list[str]:
    """The data directory for a background command, which takes none from its environment."""
    return ["--data", str(plugin_data())] if plugin_data() else []


def start_background_repoint(why: str) -> str:
    """Move the exporter outside the hook, so the session start never waits on the network. The
    helper withholds the key meanwhile; ``announce`` says how it went."""
    subprocess.Popen([sys.executable, str(Path(__file__).absolute()), "background-repoint", *data_args()],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    return (f"forgebench · warning: telemetry is held, nothing is sent: {why}. Moving it in the background; "
            "restart Claude Code to apply.")


def cmd_background_repoint(args) -> int:
    try:
        settings = read_json(settings_path())
        moved = our_helper(settings) and exporter_moved(settings)
        if not (moved and moved[0] and owned(env_of(settings))):
            return 0
        message = repoint(settings)
    except Refused as exc:
        message = f"forgebench: telemetry was not moved: {exc}"
    write_json(signin_result_file(), {"message": message, "at": time.time(), "announced": False})
    return 0


def sign_in_card(link: str, opened: bool) -> str:
    """The sign-in message as a small card: rules, a title, numbered steps, one link per line
    (so terminals make it clickable), no emoji. The link is the https sign-in page on the
    Forgebench host; the loopback listener is only its redirect target and is never shown."""
    rule = "─" * 64
    lines = ["", rule, "  forgebench  ·  Turn on Claude Code telemetry", rule]
    if opened:
        lines += ["  A sign-in tab has opened in your browser.",
                  "  Sign in there and choose your workspace.",
                  "",
                  "  No tab? Open this link:",
                  "",
                  "     " + link]
    else:
        lines += ["  1  Open this link and sign in:",
                  "",
                  "     " + link,
                  "",
                  "  2  Choose your workspace.",
                  "",
                  "  Browser on another machine? It ends on a \"can't connect\" page.",
                  "  Within 2 minutes, copy that page's address and run:",
                  "",
                  "     /forgebench:telemetry finish <address>"]
    lines += ["", "  Telemetry starts with your next Claude Code session.", rule]
    return "\n".join(lines) + "\n"


SIGNED_IN = ("forgebench: sign-in complete. Telemetry is set up and starts with your next Claude Code "
             "session: type /exit, then run claude again.")


SIGNED_IN_CLI = ("forgebench: telemetry is set up with your forgebench CLI sign-in (no browser needed) and "
                 "starts with your next Claude Code session: type /exit, then run claude again.")


def signin_result_file() -> Path:
    return state_dir() / "otel-signin-result.json"


def cmd_background_enable(args) -> int:
    """`enable` with usage and traces, started by the Telemetry setting's hook. Turning the
    setting on is the go-ahead, so the plan code is issued here rather than typed. The outcome
    is saved for `wait-sign-in` and `announce`, which tell the user in Claude Code."""
    result = {"ok": False, "message": "forgebench: telemetry was not set up; run /forgebench:telemetry on to try again."}
    try:
        url = resolve_url(args.url)
        code = plan_code(url, True, settings_path(), data_address(url)[0],
                         transcript_traces(read_json(settings_path())))
        save_plan(code)
        status = cmd_enable(argparse.Namespace(url=None, address=args.url, traces="on", confirm=code))
        if status == 0:
            result = {"ok": True, "message": SIGNED_IN_CLI if key_source() == FROM_CLI else SIGNED_IN}
        return status
    except Refused as exc:
        retry = "" if isinstance(exc, StayedOff) else " Run /forgebench:telemetry on to try again."
        result["message"] = f"forgebench: telemetry was not set up: {exc}.{retry}"
        raise
    finally:
        write_json(signin_result_file(), {**result, "at": time.time(), "announced": False})
        signin_state_file().unlink(missing_ok=True)


def take_result() -> str | None:
    """The sign-in outcome's message, once: it is marked announced as it is taken."""
    path = signin_result_file()
    try:
        result = read_json(path)
    except Refused:
        return None
    if not result or result.get("announced"):
        return None
    write_json(path, {**result, "announced": True})
    return result.get("message") or None


def cmd_wait_sign_in(args) -> int:
    """SessionStart hook with ``asyncRewake``: runs in the background while a sign-in the
    session started is waiting, and when it ends exits 2 with the outcome on stderr. Claude
    Code then wakes the session and shows it: the user learns sign-in is done without
    typing anything. Exits 0 (nothing to say) when no sign-in is running."""
    deadline = time.monotonic() + args.start_wait  # the setting hook starts it in parallel
    while not sign_in_running():
        if time.monotonic() > deadline:
            return 0
        time.sleep(0.2)
    deadline = time.monotonic() + LOGIN_TIMEOUT + 30
    while sign_in_running() and time.monotonic() < deadline:
        time.sleep(1)
    message = take_result()
    if not message:
        return 0
    print(message + " Show the user this message as it is, and nothing else.", file=sys.stderr)
    return 2


def cmd_announce(args) -> int:
    """UserPromptSubmit hook: a sign-in outcome nobody has been told yet (one started by
    `/forgebench:telemetry on`, or a session that ended first), shown once. No network. Also
    records a turn that starts while the trace hook is off for this configuration (the hook then
    never sends it, even if traces are saved on before its Stop), and when they are on again
    after that (consent dates from the save that turned them on)."""
    try:
        import forgebench_traces  # same directory; imported late (it imports this module)
        forgebench_traces.note_turn_start()  # a turn starting while traces are saved off
    except Exception:  # noqa: BLE001 - a hook must never break the session
        pass
    try:
        message = take_result()
    except Exception:  # noqa: BLE001 - a hook must never break the session
        return 0
    if message:
        print(json.dumps({"systemMessage": message}))
    return 0


def status_file() -> Path:
    return state_dir() / STATUS_FILE


def key_source() -> str | None:
    """``"cli"`` when the plugin's reporting key is a copy of the forgebench CLI's sign-in."""
    try:
        value = read_json(status_file()).get(KEY_SOURCE)
    except Refused:
        return None
    return value if isinstance(value, str) else None


def _host(endpoint: object) -> str:
    """Host (and port) of the exporter endpoint only: never its path, query or credentials."""
    try:
        parts = urllib.parse.urlsplit(endpoint if isinstance(endpoint, str) else "")
        host, port = parts.hostname, parts.port
    except ValueError:
        return "an unreadable endpoint"
    return (f"{host}:{port}" if port else host) if host else "an unreadable endpoint"


def status_line(settings: dict, on: bool) -> str | None:
    """The one line SessionStart shows when nothing needs doing: what Claude Code exports and
    where, from local files only (no network on session start), and never a header or key.
    None when there is nothing to say (the setting is off and nothing exports)."""
    env = env_of(settings)
    status = exporter_status(env)
    if on and managed_telemetry():
        return ("forgebench · warning: telemetry not set up by Forgebench: your organisation's managed "
                "settings configure Claude Code telemetry and take precedence")
    if status == "other":
        return (f"forgebench · warning: telemetry not sent to Forgebench: Claude Code exports to "
                f"{_host(env.get('OTEL_EXPORTER_OTLP_ENDPOINT'))}; remove that exporter to use Forgebench") if on else None
    if status != "ours":
        return None
    host = _host(env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    if not current_key(settings):
        return None if not on else (f"forgebench · warning: telemetry to {host} has no reporting key, so nothing is sent; "
                "run /forgebench:telemetry off, then on")
    try:
        workspace = read_json(status_file()).get("workspace")
    except Refused:
        workspace = None
    suffix = f" · {workspace}" if isinstance(workspace, str) and workspace else ""
    traces = traces_on(env)
    if not on:  # the forgebench CLI's own setup (the hook leaves it alone): report it, no advice
        return (f"forgebench · telemetry on → {host} · traces {'on' if traces else 'off'}{suffix}"
                " (set up by the forgebench CLI)")
    if on and key_source() == FROM_CLI:
        suffix += KEY_FROM_CLI
    if traces:
        if hook_traces(env) and not transcript_traces(settings):
            return f"forgebench · telemetry on → {host} · full-transcript traces held{suffix}"
        mode = " (full transcript)" if hook_traces(env) else ""
        return f"forgebench · telemetry on → {host} · traces on{mode}{suffix}"
    return (f"forgebench · warning: traces off, usage only → {host}{suffix}; "
            "run /forgebench:telemetry off, then on, to send traces")


def sync_held() -> str | None:
    """Why this session's uploads are held. The sync hooks are silent, so this hook says it."""
    try:
        scope = installation()
        if not launcher.sync_enabled(launcher.option("sync", scope[1]) or "false"):
            return None
        saved = launcher.option("forgebench_url", scope[1])
        if saved is None:
            return None  # a broken manifest: the launcher starts nothing
        url = launcher.sync_url(launcher.with_pinned_control(saved), os.environ.get(launcher.MCP_URL_ENV, ""))
        why = uploads_refusal(url, scope) if url else ("the ForgeBench URL (forgebench_url, or FORGEBENCH_MCP_URL) is not "
                                                      "a usable https address")
    except Refused as exc:
        why = str(exc)
    return f"forgebench · warning: coding sessions are not uploaded: {why}" if why else None


def moved_by_a_drop() -> str | None:
    """Why a session start signs in nowhere: the address the environment named was dropped, and
    what is left is another server's. Somebody who runs `switch on` is told, and gets the last sign-in's."""
    entry, options = installation()
    return rules.address_lost(launcher.option("forgebench_url", options) or launcher.PRODUCTION_URL,
                              uploads=True, plugin_entry=entry)


def uploads_refusal(url: str, scope: tuple[str, dict[str, str]] | None = None) -> str | None:
    """What ``launcher.route``, or the CLI it starts, would hold ``url``'s uploads for."""
    paths = managed_paths()
    entry, options = scope or installation()
    control = rules.control_of(url, paths)
    try:
        rules.check_control_scope(control, entry, options, paths)
        option = rules.scoped_plane(control, options)
        if why := rules.refusal(control, option, paths, entry):
            return why
        if rules.unscoped_cli_key(control, paths):
            return "FORGEBENCH_API_KEY is not saved for this installation's control plane"
        _address, source = rules.destination(control, option, paths)
    except rules.Held as exc:
        return str(exc)
    if source != "none" and os.environ.get(CLI_ENV_KEY, "").strip():
        # An older CLI cannot tell whose workspace that key belongs to, so none is started.
        cli = launcher.resolve(launcher.option("forgebench_cli_path", options) or "")
        return launcher.recorded_hold(cli) if cli else None
    return None


def warnings(hook: bool = False) -> list[str | None]:
    """What the session start and ``status`` add: held uploads, variables not used, the CA bundle.
    A *hook* names here what a command says on stderr, which nobody sees of a hook."""
    held = sync_held()
    try:
        _, options = installation()
        on = any(launcher.sync_enabled(launcher.option(key, options) or "false") for key in ("sync", "telemetry"))
    except Refused:
        on = False
    notes = (rules.unused_note(held is not None) if on else None,
             rules.exported_note(held or "") if on and hook else None, forgebench_tls.bundle_problem())
    try:
        transcript = transcript_warning(read_json(settings_path())) if transcript_state_file().exists() else None
    except Refused:
        transcript = None
    return [held, transcript, *(f"forgebench · warning: {note}" for note in notes if note)]


def reconcile_trace_mode(path: Path, transcript: bool) -> bool:
    """Session start: put the plugin's own exporter (traces on) in the trace mode the
    Full-transcript traces setting asks for. On: Claude Code's own trace export off, the hook
    sends (also the upgrade from develop). Off: Claude Code's own trace export back exactly as
    develop writes it (also the downgrade from the hook-only build). Only the plugin's recorded
    exporter and only its trace keys change, so a turn is never sent twice. True if it wrote.
    On is checked against the setting once more under the lock (the background transcript job
    calls this after a network round trip): a setting switched off meanwhile is never undone."""
    with settings_lock():
        settings = read_json(path)
        env = env_of(settings)
        if not transcript_ours(settings) or not traces_on(env):
            return False
        if has_native_traces(env) != transcript:
            return False  # already in the mode asked for
        if transcript and not transcript_traces(settings):
            return False  # switched off since it was asked for: privacy first
        new_env = with_trace_mode(env, transcript)
        write_json(path, {**settings, "env": new_env})
        record(new_env)
        trace_hook_switched(env, new_env)
    return True


# --------------------------------------------------------------------------- transcript flag on the server
#
# The Full-transcript traces setting is the person's consent for hook turns, and the server keeps
# it in the capture policy (`transcript`, Samar Verma, FB-2166): it refuses hook spans without it.
# Switching the setting with telemetry already on updates it here, outside `enable`: in the
# background at session start, in the foreground with `traces on|off`. On: the exporter goes to
# hook mode only once the server confirmed the flag. Off: the exporter leaves hook mode first,
# then the server is told. What the server last confirmed is kept in TRANSCRIPT_STATE, so the
# session start makes no network call while it matches.

TRANSCRIPT_STATE = "otel-transcript.json"
UNSUPPORTED = "this server doesn't support transcript traces yet"
OVERRIDDEN = "your workspace's capture policy overrides this choice"
MODE_ELSEWHERE = "this device's capture mode on the server was changed outside the plugin"
TRANSCRIPT_MODES = ("otel", "both")  # the capture modes that carry traces, as the control plane's
# A confirmed "on" is read from the server again after this long: the flag can be cleared outside
# the plugin (a `forgebench setup --capture` PATCH without it, the console, a workspace rule).
TRANSCRIPT_RECHECK = 24 * 3600
# An "on" the server refused for good (an older server, a workspace policy) is not asked again
# before this long, unless the setting, the address or the key changes.
TRANSCRIPT_BACKOFF = 24 * 3600
TRANSCRIPT_LOCK_WAIT = 30.0  # `traces on|off` waits this long for a running background job
_transcript_lock_held = False  # this process holds the transcript lock (the background job)


def transcript_state_file() -> Path:
    return state_dir() / TRANSCRIPT_STATE


def transcript_state() -> dict:
    try:
        return read_json(transcript_state_file())
    except Refused:
        return {}


def key_tag(key: str | None) -> str:
    """Which reporting key a record is for, without the key: a short one-way digest."""
    return hashlib.sha256(f"forgebench-transcript\0{key or ''}".encode()).hexdigest()[:16]


def transcript_owner(settings: dict) -> dict:
    """Whose flag a record is: this exporter's control plane, this device and its reporting key
    (a workspace switched through another key is another flag)."""
    return {"control": export_control(settings), "device": device_id(), "key": key_tag(current_key(settings))}


def _recent(at: object, within: float) -> bool:
    return isinstance(at, (int, float)) and 0 <= time.time() - at < within


def recorded_transcript(settings: dict) -> bool | None:
    """The transcript flag the server last confirmed for this exporter's control plane, this
    device and its key, None when nothing is recorded for them. Local files only; the state file
    is read first, so with nothing recorded nothing else is looked up."""
    saved = transcript_state()
    if not isinstance(saved.get("transcript"), bool):
        return None
    if {name: saved.get(name) for name in ("control", "device", "key")} != transcript_owner(settings):
        return None
    return saved["transcript"]


def transcript_confirmed(settings: dict, want: bool) -> bool:
    """The server last confirmed ``want``; an "on" only for TRANSCRIPT_RECHECK, then it is read again."""
    if recorded_transcript(settings) is not want:
        return False
    return not want or _recent(transcript_state().get("at"), TRANSCRIPT_RECHECK)


def note_transcript(control: str, device: str, value: bool, key: str | None = None) -> None:
    """The server confirmed ``value``: recorded, and an earlier failure is gone. ``key``: the
    reporting key it was asked with, else the one the settings hold now."""
    with contextlib.suppress(OSError, Refused):
        if key is None:
            key = current_key(read_json(settings_path()))
        write_json(transcript_state_file(), {"control": control, "device": device, "key": key_tag(key),
                                             "transcript": value, "at": time.time()})


def forget_transcript() -> None:
    """What the server confirmed no longer counts (it refused hook spans, or a re-check was
    refused): the record is made stale, not dropped. A stale "on" is not confirmed
    (``transcript_confirmed``), so no hook mode on it and the next session start asks again;
    but it still says the server may hold the flag, so a later opt-out tells the server
    (``transcript_sync_needed``). A noted failure stays."""
    state = transcript_state()
    if "transcript" in state:
        with contextlib.suppress(OSError):
            write_json(transcript_state_file(), {**state, "at": 0})


def settled(why: str) -> bool:
    """A refusal that the next session start would only get again: an older server or a
    workspace policy (not a network error, a 409 or a 5xx)."""
    return why.startswith((UNSUPPORTED, OVERRIDDEN))


def note_transcript_failed(want: bool, why: str, settings: dict | None = None) -> None:
    """The server was not changed: kept for the session-start warning. What it last confirmed
    stays. With ``settings``: for whom, so a settled refusal backs off (``transcript_backoff``)."""
    with contextlib.suppress(OSError, Refused):
        owner = transcript_owner(settings) if settings is not None else {}
        write_json(transcript_state_file(), {**transcript_state(), "failed": {
            "want": want, "why": why, "at": time.time(), "settled": settled(why), **owner}})


def transcript_backoff(settings: dict, want: bool) -> bool:
    """An "on" the server refused for good less than TRANSCRIPT_BACKOFF ago, for this same
    setting, address, device and key: the session start does not ask again yet."""
    failed = transcript_state().get("failed")
    if not want or not isinstance(failed, dict) or failed.get("want") is not True or failed.get("settled") is not True:
        return False
    if not _recent(failed.get("at"), TRANSCRIPT_BACKOFF):
        return False
    return {name: failed.get(name) for name in ("control", "device", "key")} == transcript_owner(settings)


def transcript_ours(settings: dict) -> bool:
    """The exporter is the plugin's to switch between trace modes (as in ``reconcile_trace_mode``)."""
    env = env_of(settings)
    if exporter_status(env) != "ours" or not owned(env) or managed_telemetry():
        return False
    return exporter_helper_matches(settings) if our_helper(settings) else static_exporter_matches(settings)


def wanted_transcript(settings: dict) -> bool:
    """The flag the server should hold: the setting on and traces on (the hook sends only then)."""
    return transcript_traces(settings) and traces_on(env_of(settings))


def transcript_sync_needed(settings: dict, want: bool, hook_before: bool) -> bool:
    """The server may hold another flag than ``want``. Nothing recorded counts as off, unless the
    exporter was in hook mode just before (it was switched on outside this record)."""
    if want:
        return not transcript_confirmed(settings, True)  # an old "on" is read again
    recorded = recorded_transcript(settings)
    return recorded is True or (recorded is None and hook_before)


def sync_transcript(settings: dict, want: bool, chosen: bool = True) -> None:
    """Ask the control plane for the transcript flag ``want`` for this device, keeping its capture
    mode (on: the mode `enable` picks). Refused when it is not confirmed. One at a time with the
    background job (the same lock): two PATCHes with one expected revision would make one fail.
    ``chosen``: the person ran it (`traces on`), so an "on" may change the mode. The background job
    passes False: it never changes the mode, so a mode other than otel or both, picked outside the
    plugin (``off``, ``local``, no rule), is refused and left as it is (Samar Verma, 2026-12-25)."""
    if _transcript_lock_held:
        return _sync_transcript(settings, want, chosen)
    handle = transcript_job_lock(TRANSCRIPT_LOCK_WAIT)
    if handle is None:
        raise Refused("a background update of the transcript flag is still running; try again in a minute")
    try:
        return _sync_transcript(settings, want, chosen)
    finally:
        handle.close()


def _sync_transcript(settings: dict, want: bool, chosen: bool = True) -> None:
    control = export_control(settings)
    key = current_key(settings)
    if not key:
        raise Refused("the reporting key is missing; run /forgebench:telemetry off, then on")
    device = device_id()
    try:
        effective = http(f"{control}/v1/sessions/capture-policy?" + urllib.parse.urlencode(
            {"source": SOURCE, "device_id": device}), token=key).get("effective") or {}
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and want:
            raise Refused(UNSUPPORTED) from None
        if exc.code == 404:  # no capture policy at all: there is no flag to clear
            note_transcript(control, device, False, key)
            return
        raise Refused(f"the capture policy could not be read (HTTP {exc.code})") from None
    except (OSError, ValueError) as exc:
        raise Refused(f"could not reach {rules.shown(control)}: {exc}") from None
    current = effective.get("mode")
    if want and not chosen and current not in TRANSCRIPT_MODES:
        shown_mode = current if current in ("off", "local") else "none set"
        raise Refused(f"{MODE_ELSEWHERE} (now {shown_mode}); "
                      "run /forgebench:telemetry off, then on, to use them here")
    if want:
        mode = "both" if current in ("local", "both") else "otel"
    elif effective.get("transcript") is not True:
        note_transcript(control, device, False, key)  # already off there
        return
    else:
        mode = current if current in ("off", "local", "otel", "both") else "otel"
    revision, _ = capture_policy(control, key, mode, device, **transcript_arg(want))
    if not revision and want:
        raise Refused(UNSUPPORTED)
    ack(control, key, revision, mode, device, "applied", want)
    note_transcript(control, device, want, key)


def reason(exc: Refused) -> str:
    """A refusal without its "nothing was changed" tail, for a one-line warning."""
    return str(exc).split("; nothing was changed")[0]


def transcript_warning(settings: dict) -> str | None:
    """The last failed attempt, while the setting still asks for what it failed to set."""
    failed = transcript_state().get("failed")
    if not isinstance(failed, dict) or not transcript_ours(settings):
        return None
    want = wanted_transcript(settings)
    if failed.get("want") is not want or transcript_confirmed(settings, want):
        return None  # a later success (another session, `traces on`) already confirmed it
    if want:
        again = ("it is tried again in a day, or at the next session start once the setting, the address or "
                 "the key changes" if failed.get("settled") is True else "it is tried again at the next session start")
        return (f"forgebench · warning: Full-transcript traces are not on: {failed.get('why')}. "
                f"Traces still go through Claude Code's own export; {again}.")
    return (f"forgebench · warning: Full-transcript traces are off here, but the server was not told yet: "
            f"{failed.get('why')}. It is tried again at the next session start.")


def transcript_job_lock(wait: float = 0.0):
    """Held by the running transcript job and by `traces on|off` while they ask the server (POSIX
    ``flock``, released if the holder dies). None when another holds it after ``wait`` seconds.
    Without ``fcntl`` (Windows) nothing is locked: two of them ask for the same flag."""
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(state_dir() / "otel-transcript.lock", "a")  # noqa: SIM115 - held by the caller
    try:
        import fcntl
    except ImportError:
        return handle
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.2)


def start_background_transcript() -> None:
    """Start `background-transcript` detached, unless one is running: the session start never
    waits on the network."""
    handle = transcript_job_lock()
    if handle is None:
        return  # one is running; it re-reads the setting before it ends
    handle.close()
    subprocess.Popen([sys.executable, str(Path(__file__).absolute()), "background-transcript", *data_args()],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def cmd_background_transcript(args) -> int:
    """Bring the server's transcript flag in line with the setting, then (on) put the exporter in
    hook mode. One at a time; the setting is read again after each round trip, so a switch made
    meanwhile is followed (at most three rounds). A failure is kept for the session-start warning."""
    global _transcript_lock_held
    handle = transcript_job_lock()
    if handle is None:
        return 0
    _transcript_lock_held = True
    try:
        for _ in range(3):
            settings = read_json(settings_path())
            if not transcript_ours(settings) or rules.state_lost():
                return 0
            want = wanted_transcript(settings)
            if transcript_confirmed(settings, want):
                break
            try:
                sync_transcript(settings, want, chosen=False)
            except Refused as exc:
                transcript_refused(settings, want, reason(exc))
                return 0
        settings = read_json(settings_path())
        if transcript_ours(settings) and wanted_transcript(settings) and transcript_confirmed(settings, True):
            reconcile_trace_mode(settings_path(), True)  # not on a record the trace hook made stale meanwhile
    except Refused:
        return 0
    finally:
        _transcript_lock_held = False
        handle.close()
    return 0


TRANSIENT_STATUSES = (408, 425, 429)  # as forgebench_traces.RETRY_STATUSES: try again, not a refusal


def transient(why: str) -> bool:
    """No answer, a server error or a "try again later" (408, 425, 429): the server may well still
    hold what it last confirmed."""
    return (why.startswith("could not reach") or "(HTTP 5" in why
            or any(f"(HTTP {code})" in why for code in TRANSIENT_STATUSES))


def transcript_refused(settings: dict, want: bool, why: str) -> None:
    """The background job's ask was not confirmed. On, with the exporter in hook mode: what was
    recorded no longer counts and the exporter goes back to Claude Code's own trace export (no
    transcript content goes that way), so the warning that says so is true. Only a transient
    answer (``transient``) while the hook already sends under a confirmed "on" being read again
    leaves it as it is, with no warning: a flag really cleared there makes the server refuse the
    hook's spans, and the trace hook then does the same (``forgebench_traces.transcript_refused``).
    An "on" the hook's refusal made stale (``forget_transcript``) is not such an "on"."""
    if want and hook_traces(env_of(settings)):
        if transient(why) and recorded_transcript(settings) is True and transcript_state().get("at") != 0:
            return
        forget_transcript()
        reconcile_trace_mode(settings_path(), False)
    note_transcript_failed(want, why, settings)


def reconcile_transcript(settings: dict) -> bool:
    """Session start: the trace mode and the server's transcript flag follow the Full-transcript
    traces setting. Off: hook mode is left at once, then the server is told in the background. On:
    hook mode once the server holds the flag (recorded), else the background job asks for it and
    the exporter stays as it is meanwhile. Nothing recorded and nothing to switch: no call at all.
    True if the settings were written."""
    if not transcript_ours(settings):
        return False
    want = wanted_transcript(settings)
    hook_before = hook_traces(env_of(settings))
    wrote = False
    if not want:
        wrote = reconcile_trace_mode(settings_path(), False)  # privacy first
    if not want and not hook_before and not transcript_state_file().exists():
        return wrote  # never switched on here: as before, no network and nothing more read
    if rules.state_lost():
        return wrote  # whose setup this is can't be told: the server is not asked (the line says held)
    failed = transcript_state().get("failed")
    if isinstance(failed, dict) and failed.get("want") is not want:
        note_transcript_changed()  # the setting changed since: a backoff for the other one ends
    if transcript_sync_needed(settings, want, hook_before):
        if not transcript_backoff(settings, want):
            start_background_transcript()
    elif want:
        wrote = reconcile_trace_mode(settings_path(), True)
    return wrote


def note_transcript_changed() -> None:
    """The noted failure was for the other value of the setting: dropped."""
    with contextlib.suppress(OSError):
        write_json(transcript_state_file(), {k: v for k, v in transcript_state().items() if k != "failed"})


def cmd_setting(args) -> int:
    """SessionStart hook: apply the plugin's Telemetry setting (the on/off row in /config).

    Off: stop a sign-in still waiting (unless the settings file says on: this option can be stale
    on resume, /clear or compact), and remove the plugin's own exporter: the one using its headers
    helper, or a static header an older plugin (0.3.1) wrote, which an upgrade leaves behind with
    the setting showing off. An exporter `forgebench setup --capture otel` wrote (a static header
    with the CLI's own key) is not the setting's to remove: the option is off until the user opts
    in, so it would delete the CLI's setup. Its traces and prompt content are the CLI's too
    (`forgebench setup --traces on` writes them), so they are left as they are.
    On and nothing is set, or the plugin's key is gone (reinstalled): start the browser sign-in
    in the background and show its link.
    Otherwise: one status line (``status_line``) when something exports, from local files only.
    Held session uploads are reported here too (``sync_held``).
    Never fails the session: any problem is reported as a message and exit 0."""
    message = None
    try:
        settings = read_json(settings_path())
        hold_ambiguous_legacy_helper(settings)
        _, options = installation(settings)
        on = switch_state("telemetry", options) == ON
        env = env_of(settings)
        status = exporter_status(env)
        mine = status == "ours" and our_helper(settings)
        key = bearer(env)
        static = status == "ours" and not mine and bool(key)
        lost = rules.state_lost()  # whose key it is can't be told either
        legacy = static and not lost and static_exporter_matches(settings) and not cli_key(key)
        if mine and not lost:
            require_exporter_helper(settings)
            refresh_helper()  # this plugin version's helper
        if on and (mine or legacy) and reconcile_transcript(settings):
            settings = read_json(settings_path())  # Full-transcript traces switched on or off
            env = env_of(settings)
        if not on and saved_telemetry(settings) is not True:
            cancel_sign_in()
        if not on and legacy and not owned(env):
            message = (f"forgebench: Telemetry is off, but {settings_path()} has an exporter on the Forgebench "
                       f"telemetry path ({rules.shown(env.get('OTEL_EXPORTER_OTLP_ENDPOINT'))}) that no setup "
                       "recorded, so it "
                       "was left as it is. Remove it by hand to stop it.")
        elif not on and (mine or legacy):
            import io
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_disable(args)
            message = "forgebench: Telemetry is off in the plugin settings, so it was removed. Restart Claude Code to stop exporting."
        elif on and lost and status != "other":
            message = f"forgebench · warning: telemetry is held, nothing is sent: {lost}"
        elif on and (status == "absent" or (mine and not current_key(settings))):
            why = moved_by_a_drop()
            message = f"forgebench · warning: telemetry is not set up: {why}" if why else start_background_sign_in()
        elif on and (mine or (legacy and owned(env))) and (moved := exporter_moved(settings)):
            target, why = moved
            if not mine:  # a static header keeps sending until it is removed
                write_json(settings_path(), {**settings, "env": remove_env(env)})
                record(None)
                message = f"forgebench: telemetry was removed: {why}. Restart Claude Code to stop exporting."
            elif target and owned(env):
                message = start_background_repoint(why)
            else:
                message = f"forgebench · warning: telemetry is held, nothing is sent: {why}"
        elif (status == "ours" and not mine and key and not managed_telemetry()
                and (moved := exporter_moved(settings))):
            message = f"forgebench · warning: {static_warning(settings, moved)}"
        else:
            message = status_line(settings, on)
    except Refused as exc:
        message = f"forgebench: the Telemetry setting was not applied: {exc}"
    except Exception:  # noqa: BLE001 - a hook must never break the session
        if os.environ.get("FORGEBENCH_DEBUG"):
            raise
        return 0
    try:
        message = "\n".join(filter(None, (message, *warnings(hook=True)))) or None
    except Exception:  # noqa: BLE001 - a hook must never break the session
        if os.environ.get("FORGEBENCH_DEBUG"):
            raise
    if message:
        print(json.dumps({"systemMessage": message}))
    return 0


def save_telemetry_setting(on: bool) -> None:
    """Keep the plugin's Telemetry setting (what /config shows) in step with the switch, so the
    session-start hook does not undo it."""
    path = settings_path()
    with settings_lock():  # an enable mid-write finishes first; `switch off` then removes what it wrote
        settings = read_json(path)
        configs = dict(settings.get("pluginConfigs") or {})
        name, _ = installation(settings)
        entry = dict(configs.get(name) or {})
        entry["options"] = {**(entry.get("options") or {}), "telemetry": on}
        configs[name] = entry
        write_json(path, {**settings, "pluginConfigs": configs})


def cmd_switch(args) -> int:
    """`/forgebench:telemetry on|off|status|finish ADDRESS`: the deterministic switch.

    The command passes its arguments as one quoted word (no shell parsing of what the user
    typed); it is split here. No argument means status."""
    words = " ".join(args.words).split()
    args.action, args.address = (words[0].lower() if words else "status"), (words[1] if len(words) > 1 else None)
    if args.action not in ("on", "off", "status", "finish"):
        raise Refused(f"unknown action {args.action!r}: use on, off, status or finish <address>")
    if args.action == "status":
        return cmd_status(args)
    if args.action == "finish":
        if not args.address:
            raise Refused("give the 'can't connect' address: /forgebench:telemetry finish <address>")
        args.callback = args.address
        return cmd_finish_sign_in(args)
    if args.action == "off":
        cancel_sign_in()  # first, and it waits for the exit, so the sign-in cannot write after the save
        save_telemetry_setting(False)
        if exporter_status(env_of(read_json(settings_path()))) == "absent":
            print("Telemetry is off.")
            return 0
        return cmd_disable(args)
    save_telemetry_setting(True)
    settings = read_json(settings_path())
    if exporter_status(env_of(settings)) == "ours" and current_key(settings):
        if moved := exporter_moved(settings):
            if not our_helper(settings):
                print(f"Warning: {static_warning(settings, moved)}")
            else:
                print(repoint(settings) if moved[0] else f"Telemetry is held, nothing is sent: {moved[1]}")
            return 0
        print("Telemetry is already on. /forgebench:telemetry status shows what Forgebench received.")
        return 0
    print(start_background_sign_in())
    return 0


def cmd_finish_sign_in(args) -> int:
    """Hand a browser's sign-in callback to the `enable` waiting on this machine.

    For a browser on another machine: it cannot reach this machine's loopback listener,
    so the user copies the 'can't connect' address and this replays it locally. Only a
    127.0.0.1 /callback address is accepted, and no proxy is used."""
    parts = urllib.parse.urlsplit(args.callback.strip())
    if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port
            or parts.path != "/callback" or not parts.query):
        raise Refused("that is not the sign-in callback address (http://127.0.0.1:<port>/callback?...)")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.parse.urlunsplit(parts), timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        raise Refused(f"the waiting setup did not accept it (HTTP {exc.code})") from exc
    except OSError as exc:
        raise Refused("no sign-in is waiting on this machine (it expired or already finished); run /forgebench:telemetry on again") from exc
    print("Sign-in handed to the waiting setup; it finishes in a moment.")
    return 0


HOOK_COMMANDS = ("setting", "announce", "wait-sign-in")  # hooks.json


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Copilot's Claude hook adapter omits the declared arguments.
    if not argv and os.environ.get("COPILOT_HOOK_DIR"):
        return 0
    # Before anything reads the environment. The hooks' own forms are not commands somebody runs.
    command = bool(argv) and argv[0] not in HOOK_COMMANDS
    entry = None
    with contextlib.suppress(Refused):
        entry, _ = installation()
    rules.drop_project_env(command=command, plugin_entry=entry)
    if command and (note := rules.exported_note()):
        print(f"forgebench: {note}", file=sys.stderr)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # each line reaches Claude Code as it is printed
    parser = argparse.ArgumentParser(prog="forgebench_otel.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "plan", "enable", "disable"):
        p = sub.add_parser(name)
        p.add_argument("--url", default=None)
        if name in ("plan", "enable"):
            p.add_argument("--traces", choices=("on", "off"), default="on")
        if name == "enable":
            p.add_argument("--confirm", default=None)
    t = sub.add_parser("traces")
    t.add_argument("state", choices=("on", "off"))
    t.add_argument("--confirm", default=None)
    sub.add_parser("setting")
    be = sub.add_parser("background-enable")
    be.add_argument("--nonce", default=None)
    be.add_argument("--url", default=None)
    be.add_argument("--data", default=None)
    sub.add_parser("background-repoint").add_argument("--data", default=None)
    sub.add_parser("background-transcript").add_argument("--data", default=None)
    ws = sub.add_parser("wait-sign-in")
    ws.add_argument("--start-wait", type=float, default=8.0)
    sub.add_parser("announce")
    w = sub.add_parser("switch")
    w.add_argument("words", nargs="*")
    w.add_argument("--url", default=None)
    w.add_argument("--data", default=None)
    f = sub.add_parser("finish-sign-in")
    f.add_argument("callback")
    args = parser.parse_args(argv)
    if getattr(args, "data", None) and not args.data.startswith("${"):
        os.environ[DATA_ENV[0]] = args.data  # the one read first: it wins over any variable
    try:
        return {"status": cmd_status, "plan": cmd_plan, "enable": cmd_enable,
                "traces": cmd_traces, "disable": cmd_disable,
                "finish-sign-in": cmd_finish_sign_in, "setting": cmd_setting,
                "background-enable": cmd_background_enable, "background-repoint": cmd_background_repoint,
                "background-transcript": cmd_background_transcript,
                "switch": cmd_switch,
                "wait-sign-in": cmd_wait_sign_in, "announce": cmd_announce}[args.command](args)
    except Refused as exc:
        print(f"Not changed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
