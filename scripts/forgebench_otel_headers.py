#!/usr/bin/env python3
"""Claude Code ``otelHeadersHelper`` for the forgebench plugin's telemetry export (FB-911).

The plugin copies this file into the forgebench state directory and names it in Claude Code's
user settings. Claude Code runs it at startup and about every 29 minutes; what it prints is the
exporter's HTTP headers. It prints the reporting key only while the plugin may export:

- the key file exists (it lives in the plugin's data directory, which Claude Code deletes when
  the plugin is uninstalled),
- the user settings do not disable the plugin (``enabledPlugins["forgebench@…"]: false``),
- the plugin's Telemetry option is not switched off there.

A workspace with its own deployment has two addresses (FB-2191): while the exporter does not
point where the workspace's data goes, it prints no key and exits 1 without removing anything.

Otherwise it removes forgebench's exporter from the user settings (so the next session starts
without it), drops the ownership record, and exits 1. Claude Code sends nothing while a headers
helper fails, and shows the failure once, in the session that ran it.

Standalone on purpose: the plugin may be gone when this runs. The launcher and
forgebench_otel.py import the address rules from here, so there is one copy. Python 3.10+, stdlib only.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import platform
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

CONFIG_NAME = "otel-helper.json"  # {"settings": <settings.json>, "key_file": <path>}
HELPER_SETTING = "otelHeadersHelper"
OWNED_KEY = "capture_owned_otel_signatures"
SOURCE = "claude_code"
PLUGIN_PREFIX = "forgebench@"
ON = frozenset({"true", "1", "yes", "y", "on", "t", "enabled"})
# The keys forgebench_otel.py writes (tests hold the two lists equal).
REMOVED_ENV = (
    "CLAUDE_CODE_ENABLE_TELEMETRY", "OTEL_LOGS_EXPORTER", "OTEL_METRICS_EXPORTER", "OTEL_TRACES_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_METRICS_INCLUDE_VERSION", "OTEL_LOGS_EXPORT_INTERVAL",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "OTEL_LOG_TOOL_CONTENT",
)
CONTENT_KEYS = ("OTEL_LOG_USER_PROMPTS", "OTEL_LOG_TOOL_DETAILS")
RESOURCE_KEY = "OTEL_RESOURCE_ATTRIBUTES"
OWN_ATTRS = ("enduser.id", "forgebench.device.id")


# --------------------------------------------------------------------------- where data goes
# The forgebench CLI's rules (its endpoints.py) for the parts of the plugin that run without the
# CLI. The saved profile is config.json's ``data_planes``; only ``forgebench login`` confirms an
# address, so the plugin reads that entry and never writes it.

OTEL_SUFFIX = "/v1/telemetry/otlp"
PLANE_ENV = "FORGEBENCH_DATA_PLANE_URL"
URL_ENV = "FORGEBENCH_URL"
PLANE_OPTION = "data_plane_url"
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


class Held(Exception):
    """Nothing may be sent; the message says why and what to do."""


def state_dir() -> Path:
    return Path(os.environ.get("FORGEBENCH_STATE_DIR") or Path.home() / ".forgebench-session-reviewer")


def canonical(url: str) -> str:
    """Scheme and host lower-cased, no default port, no trailing slash."""
    try:
        parts = urlsplit(url.strip().rstrip("/"))
        port = parts.port
    except ValueError:
        return url
    host = parts.hostname
    if not host:
        return url
    scheme = parts.scheme.lower()
    host = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path, parts.query, ""))


def same(left: str | None, right: str | None) -> bool:
    return bool(left) and bool(right) and canonical(left) == canonical(right)


def origin(value: object) -> str | None:
    """``https://host[:port]`` (http only for loopback) with nothing else, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip().rstrip("/")
    if any(ch.isspace() for ch in text) or set("*?#@\\") & set(text):
        return None
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError:
        return None
    host = parts.hostname
    if not host or parts.path or parts.netloc.endswith(":"):
        return None
    if parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK):
        return canonical(text)
    return None


def profiles() -> dict:
    try:
        value = _read(state_dir() / "config.json").get("data_planes")
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}


def profile(control: str) -> dict | None:
    return profiles().get(canonical(control))


def state_of(record: dict | None) -> str | None:
    if record is None:
        return None
    if record.get("state"):
        return record["state"]
    if record.get("origin"):
        return "confirmed"
    return "unconfirmed" if record.get("reason") == "unconfirmed" else "unknown"


def managed_paths() -> list[Path]:
    """Claude Code's managed settings file and drop-ins, where the forgebench CLI looks for them
    (on Windows Program Files, not ProgramData). A drop-in directory that exists but cannot be
    listed is returned itself, so that reading it fails: it may hold the pin."""
    system = platform.system()
    if system == "Darwin":
        base = Path("/Library/Application Support/ClaudeCode")
    elif system == "Windows":
        base = Path(r"C:\Program Files\ClaudeCode")
    else:
        base = Path("/etc/claude-code")
    override = os.environ.get("FORGEBENCH_MANAGED_SETTINGS")  # tests and unusual installs
    paths = [Path(override)] if override else [base / "managed-settings.json"]
    drop_in = paths[0].parent / "managed-settings.d"
    try:
        names = os.listdir(drop_in)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        paths.append(drop_in)
    else:
        paths += sorted(drop_in / name for name in names if name.endswith(".json"))
    return paths


@contextlib.contextmanager
def config_lock(directory: Path):
    """The CLI's lock on ``config.json`` (its ``locking.file_lock`` on ``config.lock``), so that
    neither side overwrites what the other just saved."""
    fd = os.open(directory / "config.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # gives up after ten tries: ask again
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EDEADLK, errno.EACCES):
                        raise
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)  # released when the descriptor closes
            yield
    finally:
        os.close(fd)


def pin(paths: list[Path]) -> tuple[str | None, str | None, list[str]]:
    """``(control, plane, unreadable files)`` from ``env`` in the managed settings: the
    administrator's pin. A control URL counts only beside a plane."""
    env: dict = {}
    broken: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8-sig")
            document = json.loads(text) if text.strip() else {}
            if not isinstance(document, dict):
                raise ValueError(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            broken.append(str(path))
            continue
        if isinstance(document.get("env"), dict):
            env.update(document["env"])
    plane = str(env.get(PLANE_ENV) or "").strip()
    control = str(env.get(URL_ENV) or "").strip().rstrip("/") if plane else ""
    return control or None, plane or None, broken


def control_of(url: str, paths: list[Path]) -> str:
    """The control plane of ``url``: itself, unless it is a data plane this machine uses or used."""
    known = profiles()
    if canonical(url) in known:
        return url
    for control, record in known.items():
        if any(same(address, url) for address in (record.get("origin"), *(record.get("previous") or []))):
            return control
    pinned_control, pinned, _ = pin(paths)
    if pinned_control and same(origin(pinned), url):
        return pinned_control
    return url


def destination(control: str, option: str | None, paths: list[Path]) -> tuple[str, str]:
    """``(address, source)``: where sessions and telemetry go for ``control``; source is
    "none" (no plane), "admin", "option", "env" or "saved". Raises Held when unknown."""
    record = profile(control)
    state = state_of(record)
    pinned_control, pinned, broken = pin(paths)
    again = f"run `forgebench login --url {control}`"
    if broken and not pinned and state != "confirmed":
        raise Held(f"your administrator's settings file can't be read ({', '.join(broken)})")
    if pinned_control and not same(control, pinned_control):
        raise Held(f"your administrator pinned ForgeBench to {pinned_control}, not {control}")
    named = [(name, value.strip()) for name, value in
             (("the data_plane_url option", option), (PLANE_ENV, os.environ.get(PLANE_ENV)))
             if value and value.strip()]
    if pinned:
        address, source = origin(pinned), "admin"
        if address is None:
            raise Held(f"the administrator's {PLANE_ENV} ({pinned}) is not an https origin")
        for name, value in named:
            if not same(origin(value), address):
                raise Held(f"{name} is {value}, but your administrator pinned the data plane to {address}")
    elif named:
        name, value = named[0]
        address, source = origin(value), "env" if name == PLANE_ENV else "option"
        if address is None:
            raise Held(f"{name} must be https://host[:port] with no path; got {value}")
    elif state in (None, "none"):
        return control, "none"
    elif state == "confirmed" and record.get("origin"):
        return record["origin"], "saved"
    elif (record.get("reason") or state) == "unconfirmed":
        raise Held(f"your workspace's data goes to its own ForgeBench deployment ({record.get('pending')}), "
                   f"which is not confirmed on this machine; {again}")
    else:
        raise Held(f"your workspace's ForgeBench deployment cannot be used right now "
                   f"({record.get('reason') or state}); {again}")
    listed = (state not in (None, "none") and record.get("reason") not in ("removed", "lookup", "tenant")
              and not same(record.get("pending") or record.get("origin"), control))
    if same(address, control) and listed:
        raise Held(f"the data plane is set to {address}, the control plane itself, but ForgeBench lists a "
                   "separate deployment for this workspace")
    return address, source


def plugin_option(settings: dict, paths: list[Path], key: str) -> str | None:
    """``pluginConfigs["forgebench@…"].options[key]``, managed (last file first) before user."""
    documents = []
    for path in reversed(paths):
        try:
            documents.append(_read(path))
        except (OSError, ValueError):
            continue
    for document in (*documents, settings):
        configs = document.get("pluginConfigs")
        for name, entry in (configs.items() if isinstance(configs, dict) else ()):
            options = entry.get("options") if isinstance(entry, dict) and name.startswith(PLUGIN_PREFIX) else None
            value = options.get(key) if isinstance(options, dict) else None
            if isinstance(value, str) and value.strip() and not value.strip().startswith("${"):
                return value.strip().strip("'\"").strip()
    return None


def hold_reason(settings: dict, control: str | None) -> str | None:
    """Why the configured exporter must get no key now, or None. ``control``: recorded at setup
    when it differs from the exporter's address."""
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    endpoint = str(env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").rstrip("/")
    if not endpoint.endswith(OTEL_SUFFIX):
        return None
    base = endpoint.removesuffix(OTEL_SUFFIX)
    paths = managed_paths()
    control = control or control_of(base, paths)
    try:
        address, _ = destination(control, plugin_option(settings, paths, PLANE_OPTION), paths)
    except Held as exc:
        return str(exc)
    if canonical(address) != canonical(base):
        return f"this workspace's data now goes to {address}, not {base}; run /forgebench:telemetry off, then on"
    return None


# --------------------------------------------------------------------------- the helper


def _read(path: Path) -> dict:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(path)
    return value


def _write(path: Path, value: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".forgebench-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(value, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ours(settings: dict) -> bool:
    command = settings.get(HELPER_SETTING)
    return isinstance(command, str) and Path(__file__).name in command


def stop_reason(settings: dict, key_file: Path) -> str | None:
    try:
        if not key_file.read_text().strip():
            return "the forgebench plugin is uninstalled (no reporting key)"
    except OSError:
        return "the forgebench plugin is uninstalled (no reporting key)"
    enabled = settings.get("enabledPlugins")
    states = [v for k, v in enabled.items() if k.startswith(PLUGIN_PREFIX)] if isinstance(enabled, dict) else []
    if states and not any(v is True for v in states):
        return "the forgebench plugin is disabled"
    configs = settings.get("pluginConfigs")
    for name, entry in (configs.items() if isinstance(configs, dict) else ()):
        options = entry.get("options") if isinstance(entry, dict) and name.startswith(PLUGIN_PREFIX) else None
        if isinstance(options, dict) and "telemetry" in options:
            if str(options["telemetry"]).strip().strip("'\"").lower() not in ON:
                return "the forgebench plugin's Telemetry setting is off"
    return None


def without_export(settings: dict) -> dict:
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    env = {k: v for k, v in env.items()
           if k not in REMOVED_ENV and not (k in CONTENT_KEYS and v == "1")}
    pairs = [p for p in (env.get(RESOURCE_KEY) or "").split(",")
             if p.strip() and p.split("=", 1)[0].strip() not in OWN_ATTRS]
    if pairs:
        env[RESOURCE_KEY] = ",".join(pairs)
    else:
        env.pop(RESOURCE_KEY, None)
    out = {k: v for k, v in settings.items() if k not in (HELPER_SETTING, "env")}
    if env:
        out["env"] = env
    return out


def clean_up(settings_path: Path) -> None:
    """Remove forgebench's exporter, but only while the settings still name this helper."""
    try:
        settings = _read(settings_path)
    except (OSError, ValueError):
        return
    if not _ours(settings):
        return
    _write(settings_path, without_export(settings))
    owned_path = Path(__file__).resolve().parent / "config.json"
    with config_lock(owned_path.parent):
        try:
            config = _read(owned_path)
        except (OSError, ValueError):
            return
        signatures = config.get(OWNED_KEY)
        if isinstance(signatures, dict) and SOURCE in signatures:
            signatures = {k: v for k, v in signatures.items() if k != SOURCE}
            if signatures:
                config[OWNED_KEY] = signatures
            else:
                config.pop(OWNED_KEY)
            _write(owned_path, config)


def main() -> int:
    try:
        config = _read(Path(__file__).resolve().parent / CONFIG_NAME)
        settings_path, key_file = Path(config["settings"]), Path(config["key_file"])
    except (OSError, ValueError, KeyError, TypeError):
        print("forgebench: telemetry helper is not configured", file=sys.stderr)
        return 1
    try:
        settings = _read(settings_path)
    except (OSError, ValueError):
        settings = {}
    reason = stop_reason(settings, key_file)
    if reason:
        try:
            clean_up(settings_path)
        except OSError:
            pass
        print(f"forgebench: telemetry export stopped: {reason}; it was removed from {settings_path}",
              file=sys.stderr)
        return 1
    held = hold_reason(settings, config.get("control"))
    if held:  # temporary: the key is withheld, the exporter stays
        print(f"forgebench: telemetry is held, nothing is sent: {held}", file=sys.stderr)
        return 1
    print(json.dumps({"Authorization": "Bearer " + key_file.read_text().strip()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
