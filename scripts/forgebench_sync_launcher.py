#!/usr/bin/env python3
"""Run the forgebench CLI fully detached from a Claude Code hook, then exit.

Usage (what ``hooks/hooks.json`` runs, exec form, no shell)::

    forgebench_sync_launcher.py sync --quiet

``sync`` is read from the ``CLAUDE_PLUGIN_OPTION_SYNC`` environment Claude Code exports to
hooks; when it is empty or unsubstituted (the Claude desktop app skips ``userConfig``
defaults), from the installation's saved settings, then the staged manifest's default. A saved
off applies even if a running session still exports on. ``forgebench_cli_path``,
``forgebench_url`` and ``data_plane_url`` are read from the user and managed settings files; the
first two also from ``CLAUDE_PLUGIN_OPTION_*`` (Claude Code exports the user's own saved options,
and 0.3.7 read them there). Variables a repository's settings put in the
environment are dropped first (``forgebench_otel_headers.drop_project_env``). The older
positional form ``<sync> <forgebench-cli> sync --quiet --url <url>`` still works.

Option values lose whitespace and one layer of surrounding quotes. ``sync`` is ON for
true/1/yes/y/on/t/enabled (case-insensitive); empty or unsubstituted means "not set" and takes
the manifest default (on); anything else (false/0/no/n/off/f/disabled or any unrecognised
value) is off, since sync uploads coding sessions. A missing or corrupt manifest skips sync
silently: there is no built-in URL fallback, so a broken dev edition never syncs to production.
URLs must be https (http only for loopback) with no userinfo or whitespace. The CLI path is a
bare command name (PATH, ~/.local/bin) or an absolute path; relative paths with a separator are
refused. Empty argv behaves as ``sync --quiet``.

Why a launcher: a plugin's SessionEnd hook has a fixed ~1.5 s budget, and when
Claude Code cancels a hook it SIGTERMs the hook's whole process tree.
``start_new_session`` alone does not escape that; a double fork does (fork,
setsid, fork: the grandchild is reparented to init, so it is no longer a
descendant of the hook). This process forks and returns at once; the
grandchild reads the hook payload from stdin, then runs the CLI with it on
stdin, detached from the hook's stdout and stderr.

A workspace with its own deployment has two addresses (FB-2191): sign-in stays on the
control plane (``forgebench_url``) and uploads go to the data plane (the ``data_plane_url``
option, the administrator's pin or the CLI's saved profile; ``FORGEBENCH_DATA_PLANE_URL`` only
when one of those names the same address).
A CLI that knows about planes gets the control URL and applies those rules itself; an older
one sends everything to ``--url``, so it gets the data plane's, or is not started. An older CLI
keeps keys per URL: without one saved for the deployment's it uploads nothing, and says nothing.

It never fails the hook: whatever goes wrong (CLI missing, bad arguments) the
exit status is 0 and nothing is printed. The ``--url`` value loses a trailing
slash, and plain ``http://`` is refused unless the host is loopback. POSIX only: without ``os.fork`` and
``os.setsid`` it exits 0 before reading or uploading anything. The Windows
detach (creationflags) is follow-up #1146 (#1060). Python 3.10+, stdlib only.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePath
from urllib.parse import urlsplit

sys.path.append(str(Path(__file__).resolve().parent))  # when loaded from its path, not run as a script
import forgebench_otel_headers as rules  # noqa: E402  (same directory: the address rules)

PAYLOAD_LIMIT = 1 << 20
PAYLOAD_WAIT = 2.0  # seconds to wait for a hook payload nobody finishes writing
CLI_TIMEOUT = 300.0
SYNC_ON = frozenset({"true", "1", "yes", "y", "on", "t", "enabled"})
SYNC_OFF = frozenset({"false", "0", "no", "n", "off", "f", "disabled"})  # documentation: anything not ON is off
PRODUCTION_URL = rules.PRODUCTION_URL
MCP_URL_ENV = "FORGEBENCH_MCP_URL"
MCP_SUFFIX = "/mcp"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MANIFEST = Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json"
# The edition's URL and CLI defaults. Not install-dialog options (only ``sync`` is asked), so
# they live beside the manifest; release staging rewrites this file per edition.
DEFAULTS = MANIFEST.with_name("defaults.json")
# The options plugin.json declares.
DECLARED = frozenset({"sync", "telemetry"})
# No longer declared, but Claude Code still exports them from the user's saved options, and 0.3.7
# took them from the environment. ``rules.drop_project_env`` keeps a repository from setting them.
ALSO_READ = frozenset({"forgebench_url", "forgebench_cli_path"})


def manifest_default(key: str) -> str | None:
    """The staged manifest's default for option ``key`` (the edition's own).

    None when the manifest is missing or corrupt: there is deliberately no built-in fallback,
    so a broken dev or staging edition can never sync to production.
    """
    try:
        config = json.loads(MANIFEST.read_text())["userConfig"]
        value = config[key]["default"] if key in config else json.loads(DEFAULTS.read_text())[key]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if isinstance(value, bool):
        return str(value).lower()
    return value if isinstance(value, str) and value.strip() else None


def unquote(value: str) -> str:
    """``value`` stripped of whitespace and one layer of matching surrounding quotes."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def is_unset(value: str) -> bool:
    """Empty or an unsubstituted ``${...}``: the desktop app skipped the default."""
    value = unquote(value)
    return not value or value.startswith("${")


def managed_settings_paths() -> list[Path]:
    """Claude Code's managed settings file and its drop-in directory, most specific last."""
    return rules.managed_paths()


def user_settings_path() -> Path:
    return rules.user_settings_path()


def install_marketplace(root: PurePath | None = None) -> str | None:
    script = Path(__file__)
    # Keep the invocation path first so a symlinked cache entry still identifies the installation.
    roots = (root,) if root is not None else (script.absolute().parent.parent, script.resolve().parent.parent)
    return rules.install_marketplace(*roots)


def installation(paths: list[Path], settings: dict | None = None,
                 marketplace: str | None = None) -> tuple[str, dict[str, str]]:
    if settings is None:
        path = user_settings_path()
        try:
            settings = rules.read_object(path)
        except (OSError, ValueError):
            raise rules.Held(f"the Claude settings file cannot be read ({path})") from None
    return rules.plugin_options(settings, paths, "forgebench@" + marketplace if marketplace else None,
                                manifest_default("marketplace") or "forgebench")


def option(key: str, saved: dict[str, str] | None = None) -> str | None:
    """Read a hook option, this installation's saved value, or its edition default."""
    if saved is None:
        _, saved = installation(managed_settings_paths(), marketplace=install_marketplace())
    if key == "sync" and key in saved and not sync_enabled(saved[key]):
        return "false"
    value = os.environ.get(f"CLAUDE_PLUGIN_OPTION_{key.upper()}", "")
    if key in DECLARED | ALSO_READ and not is_unset(value):
        return unquote(value)
    return saved.get(key) or manifest_default(key)


def read_payload() -> bytes:
    """The hook JSON from stdin, bounded in size and time; empty on a terminal."""
    try:
        if os.isatty(0):
            return b""
        chunks: list[bytes] = []
        size = 0
        deadline = time.monotonic() + PAYLOAD_WAIT
        while size < PAYLOAD_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([0], [], [], remaining)[0]:
                break
            chunk = os.read(0, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)[:PAYLOAD_LIMIT]
    except OSError:
        return b""


def resolve(cli: str) -> str | None:
    """``cli`` as an executable path.

    A bare name is looked up on PATH and ~/.local/bin; an absolute path is used as is; a
    relative path with a separator is refused (never resolved against the hook's cwd).
    """
    if os.sep in cli or "/" in cli:
        return cli if os.path.isabs(cli) and os.access(cli, os.X_OK) else None
    local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
    return shutil.which(cli) or shutil.which(cli, path=local_bin)


def detach() -> bool:
    """Double fork. True in the grandchild; the other two processes never return."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    return True


def sync_enabled(value: str) -> bool:
    """ON for true/1/yes/y/on/t/enabled (case-insensitive, quotes stripped).

    Empty or unsubstituted means "not set": the manifest default (true). Anything else,
    including the explicit off words and every unrecognised value, is off: sync uploads
    coding sessions, so ambiguity stays off.
    """
    if is_unset(value):
        value = manifest_default("sync") or ""
    return unquote(value).lower() in SYNC_ON


def sync_url(value: str, env_mcp_url: str = "") -> str | None:
    """The base URL to upload to, or None to refuse (nothing is uploaded).

    An empty (or unsubstituted) value, as the Claude desktop app passes when it
    skips userConfig defaults, falls back to the manifest default. A trailing slash is stripped (no ``//mcp``-style joins downstream). Session
    content is only sent over https; plain http is accepted for loopback hosts
    (the local stack) and refused for anything else. When the option is still the
    production default and the managed settings' ``FORGEBENCH_MCP_URL`` names a
    deployment, that deployment wins: the fallback for a Claude Code that does not
    honour the managed ``pluginConfigs`` entry.
    """
    url = unquote(value).rstrip("/")
    if is_unset(url):  # desktop app: option empty or unsubstituted
        url = (manifest_default("forgebench_url") or "").rstrip("/")
    env_url = unquote(env_mcp_url).rstrip("/")
    if url == PRODUCTION_URL and env_url:
        url = env_url.removesuffix(MCP_SUFFIX).rstrip("/")
    if not url or any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return None
    if "@" in parts.netloc:  # userinfo: https://x@evil.com
        return None
    if parts.scheme == "https" and host:
        return url
    if parts.scheme == "http" and host in LOOPBACK_HOSTS:
        return url
    return None


def url_flag(arg: str) -> tuple[str, str | None] | None:
    """``(spelling, value-or-None)`` when ``arg`` is ``--url`` or an unambiguous prefix of it.

    argparse accepts a long-option prefix that resolves to exactly one option of the
    subcommand (``--u``, ``--ur``), in both the ``--ur V`` and ``--ur=V`` forms. The
    ``sync`` subparser has no other ``--u...`` option, so each such spelling is the URL.
    Prefixes shorter than three characters (``--``) are not treated as one.
    """
    name, eq, value = arg.partition("=")
    if len(name) < 3 or not "--url".startswith(name):
        return None
    return name, (value if eq else None)


def with_url(args: list[str], env_mcp_url: str = "") -> list[str] | None:
    """``args`` with every ``--url`` value validated, in each spelling argparse resolves to it.

    Each value is read the way argparse reads it (the next token for ``--url V``, the
    text after ``=`` for ``--url=V``), so the URL the CLI uses is the one checked.
    None when any value must be refused.
    """
    checked: list[str] = []
    index = 0
    while index < len(args):
        flag = url_flag(args[index])
        if flag is None:
            checked.append(args[index])
            index += 1
            continue
        name, value = flag
        if value is None:
            # A trailing bare --url (empty value dropped by the host) takes the manifest default.
            url = sync_url(args[index + 1] if index + 1 < len(args) else "", env_mcp_url)
            if url is None:
                return None
            checked += [name, url]
            index += 2
        else:
            url = sync_url(value, env_mcp_url)
            if url is None:
                return None
            checked.append(f"{name}={url}")
            index += 1
    return checked


def url_argument(args: list[str]) -> tuple[int, str, str] | None:
    """``(index, prefix, url)`` of the last ``--url`` value, as argparse reads it."""
    found = None
    for index, arg in enumerate(args):
        flag = url_flag(arg)
        if flag and flag[1] is not None:
            found = (index, f"{flag[0]}=", flag[1])
        elif flag and index + 1 < len(args):
            found = (index + 1, "", args[index + 1])
    return found


def knows_planes(executable: str) -> bool | None:
    """None when the CLI could not be asked."""
    try:
        shown = subprocess.run([executable, "sync", "--help"], stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return b"--data-plane-url" in shown.stdout if shown.returncode == 0 else None


# The launcher's own hold, recorded for the session start, which has no time to ask the CLI.
HOLD_RECORD = "sync-held.json"
CLI_HOLDS = {
    "old": ("FORGEBENCH_API_KEY is set and the forgebench CLI is too old to check it against your deployment; "
            "update the CLI, or unset the variable"),
    "unasked": ("FORGEBENCH_API_KEY is set and `forgebench sync --help` failed, so the CLI cannot be trusted to "
                "check it against your deployment; repair the CLI, or unset the variable"),
}


def record_hold(executable: str, why: str | None) -> None:
    path = rules.state_dir() / HOLD_RECORD
    with contextlib.suppress(OSError):
        if why is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(json.dumps({"why": why, "cli": executable, "stamp": os.stat(executable).st_mtime_ns}))


def recorded_hold(executable: str) -> str | None:
    """What the launcher last held for, while the CLI is still the one it asked."""
    try:
        value = rules.read_object(rules.state_dir() / HOLD_RECORD)
        same_cli = value.get("cli") == executable and value.get("stamp") == os.stat(executable).st_mtime_ns
    except (OSError, ValueError):
        return None
    return CLI_HOLDS.get(str(value.get("why"))) if same_cli else None


def route(args: list[str], executable: str, settings: tuple[str, dict[str, str]] | None = None,
          paths: list[Path] | None = None) -> list[str] | None:
    """The CLI's arguments, or None to send nothing. Without a plane they are what they were,
    and the CLI is not asked anything."""
    paths = managed_settings_paths() if paths is None else paths
    try:
        scope = installation(paths, marketplace=install_marketplace())
    except rules.Held:
        return None
    entry, saved = scope
    if (settings is not None and settings != scope) or ("sync" in saved and not sync_enabled(saved["sync"])):
        return None  # the saved options changed while the hook detached, or sync is disabled
    # A plane is only forwarded after this installation's settings have confirmed it.
    flags = (arg.partition("=")[0] for arg in args)
    if any(flag.startswith("--da") and "--data-plane-url".startswith(flag) for flag in flags):
        return None
    found = url_argument(args)
    if found is None:
        saved_url = option("forgebench_url", saved)
        if saved_url is None:
            return None
        url = sync_url(with_pinned_control(saved_url), os.environ.get(MCP_URL_ENV, ""))
        if url is None:
            return None
        args = [*args, "--url", url]
        found = len(args) - 1, "", url
    index, prefix, url = found
    control = rules.control_of(url, paths)
    try:
        rules.check_control_scope(control, entry, saved, paths)
        plane = rules.scoped_plane(control, saved)
        if plane:
            rules.destination(control, plane, paths)
    except rules.Held:
        return None
    if rules.refusal(control, plane, paths, entry) or rules.unscoped_cli_key(control, paths):
        return None  # the SessionStart hook says why
    if not (plane or rules.pin(paths)[1] or os.environ.get(rules.PLANE_ENV, "").strip()
            or rules.state_of(rules.profile(control)) not in (None, "none")):
        return args
    args = list(args)
    knows = knows_planes(executable)
    if knows:
        record_hold(executable, None)
        args[index] = prefix + control
        # As a flag: the CLI takes an address from the environment only when something confirms it.
        return args + (["--data-plane-url", plane] if plane else [])
    # An older CLI cannot tell whose workspace an exported key belongs to.
    keyed = bool(os.environ.get("FORGEBENCH_API_KEY", "").strip())
    record_hold(executable, ("unasked" if knows is None else "old") if keyed else None)
    if keyed:
        return None
    try:
        target, _ = rules.destination(control, plane, paths)
    except rules.Held:
        return None
    args[index] = prefix + target
    return args


def with_pinned_control(url: str) -> str:
    """The administrator's control URL, when a plane is pinned and ``url`` is only the default."""
    if not (is_unset(url) or unquote(url).rstrip("/") == PRODUCTION_URL):
        return url
    return rules.pin(managed_settings_paths())[0] or url


def can_detach() -> bool:
    return hasattr(os, "fork") and hasattr(os, "setsid")


def main(argv: list[str]) -> int:
    if not can_detach():
        return 0
    paths = managed_settings_paths()
    try:
        settings = installation(paths, marketplace=install_marketplace())
    except rules.Held:
        return 0  # the SessionStart hook says why
    entry, saved = settings
    rules.drop_project_env(plugin_entry=entry)
    if not argv:  # host ignored the exec-form args: behave as the hook form
        argv = ["sync", "--quiet"]
    if argv[0] == "sync":
        # Hook form: options come from CLAUDE_PLUGIN_OPTION_* env vars, so a dropped empty
        # argument cannot shift anything. Defaults come from the staged manifest.
        sync, cli, url = (option(key, saved) for key in ("sync", "forgebench_cli_path", "forgebench_url"))
        if None in (sync, cli, url):
            return 0  # manifest missing or corrupt: never guess (a broken dev edition must not hit prod)
        if sync_enabled(sync):
            url = with_pinned_control(url)
        rest = [*argv, "--url", url]
    elif len(argv) >= 2:
        sync, cli, *rest = argv  # legacy positional form: <sync> <cli> sync ...
    else:
        return 0
    if not rest or rest[0] != "sync" or not sync_enabled(sync) or ("sync" in saved and not sync_enabled(saved["sync"])):
        return 0
    cli = manifest_default("forgebench_cli_path") if is_unset(cli) else unquote(cli)
    if cli is None:
        return 0
    checked = with_url(rest, os.environ.get(MCP_URL_ENV, ""))
    if checked is None:
        return 0  # an unusable or insecure upload URL: send nothing
    rest = checked
    try:
        detach()
    except OSError:
        return 0  # could not fork: drop this sync rather than fail the hook
    try:
        payload = read_payload()
        executable = resolve(cli)
        routed = route(rest, executable, settings, paths) if executable is not None else None
        if routed is not None:
            subprocess.run(
                [executable, *routed],
                input=payload,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=CLI_TIMEOUT,
                check=False,
            )
    except Exception:  # noqa: BLE001 - a sync hook must never be noisy or fatal
        pass
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
