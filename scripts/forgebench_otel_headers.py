#!/usr/bin/env python3
"""Claude Code ``otelHeadersHelper`` for the forgebench plugin's telemetry export (FB-911).

The plugin copies this file into the forgebench state directory and names it in Claude Code's
user settings. Claude Code runs it at startup and about every 29 minutes; what it prints is the
exporter's HTTP headers. It prints the reporting key only while the plugin may export:

- the key file exists (it lives in the plugin's data directory, which Claude Code deletes when
  the plugin is uninstalled),
- the user settings do not disable the plugin (``enabledPlugins["forgebench@…"]: false``),
- the plugin's Telemetry option is not switched off there.

Otherwise it removes forgebench's exporter from the user settings (so the next session starts
without it), drops the ownership record, and exits 1. Claude Code sends nothing while a headers
helper fails, and shows the failure once, in the session that ran it.

Standalone on purpose: the plugin may be gone when this runs. Python 3.10+, stdlib only.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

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
    print(json.dumps({"Authorization": "Bearer " + key_file.read_text().strip()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
