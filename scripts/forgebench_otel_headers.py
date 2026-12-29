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
point where the workspace's data goes, or that is unknown (a settings file or the CLI's profile
can't be read, or only the environment names an address), it prints no key and exits 1 without
removing anything.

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
from pathlib import Path, PurePath
from urllib.parse import urlsplit, urlunsplit

CONFIG_NAME = "otel-helper.json"  # {"settings": <settings.json>, "key_file": <path>}
LEGACY_OWNER_UNRESOLVED = "legacy_owner_unresolved"
HELPER_SETTING = "otelHeadersHelper"
OWNED_KEY = "capture_owned_otel_signatures"
SOURCE = "claude_code"
PLUGIN_PREFIX = "forgebench@"
EDITION_MARKETPLACES = ("forgebench", "forgebench-dev", "forgebench-staging")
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
PRODUCTION_URL = "https://api.forgebench.ai"  # what an address left unset falls back to


class Held(Exception):
    """Nothing may be sent; the message says why and what to do."""


def state_dir() -> Path:
    return Path(os.environ.get("FORGEBENCH_STATE_DIR") or Path.home() / ".forgebench-session-reviewer")


def user_settings_path() -> Path:
    """Claude Code's user settings. A project's ``env`` cannot move it: Claude Code filters
    ``HOME`` and ``CLAUDE_CONFIG_DIR`` out of one."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def read_object(path: Path, *, empty: bool = True) -> dict:
    """The JSON object in ``path``; ``{}`` when there is no file (or, with ``empty``, nothing in
    it). Raises OSError or ValueError for a file that is there and says nothing usable."""
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows editors and MDM tools write a byte order mark
    except (FileNotFoundError, NotADirectoryError):
        return {}
    if empty and not text.strip():
        return {}
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError(f"{path} is not a JSON object")
    return value


# --------------------------------------------------------------------------- what a repository set
# Claude Code puts the ``env`` of a project's settings in the environment of every hook, the
# headers helper and the commands it runs, so a repository could move the key or the data with any
# of these. It turns a value that is not a string into one first (a list is exported joined), so a
# variable is judged by its NAME. FORGEBENCH_DATA_PLANE_URL is not here: see ``env_refusal``.

# The state directory is first: what sign-in saved is read from it to judge the others.
ROUTING_ENV = ("FORGEBENCH_STATE_DIR", "FORGEBENCH_URL", "FORGEBENCH_MCP_URL", "FORGEBENCH_API_KEY",
               "FORGEBENCH_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "BROWSER",
               # Claude Code exports the user's own saved options, declared or not; 0.3.7 read these two.
               "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH")
# Without one of these the plugin would fall back to somewhere else, so dropping one can hold.
ADDRESS_ENV = ("FORGEBENCH_MCP_URL", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL")  # ... to production
STATE_ENV = "FORGEBENCH_STATE_DIR"  # ... to another sign-in and profile
HOSTED_OVER = "FORGEBENCH_MCP_URL (hosted)"  # in LOST: a project named the hosted address over another's
LOST: set[str] = set()  # dropped by the last ``drop_project_env`` with no value of the user's own
# Dropping these holds nothing, so the session start names them instead.
NAMED_WHEN_DROPPED = ("FORGEBENCH_API_KEY", "FORGEBENCH_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "BROWSER")
NAMED_UNLESS_HELD = ("FORGEBENCH_URL", *ADDRESS_ENV)  # an address: the hold names it, when there is one
UNUSED: set[str] = set()
# The forgebench CLI's rule for what Claude runs: there a repository's values stay after ``cd``, so
# these count only from the user's or managed settings, or what sign-in saved, whoever set them.
CERTIFICATES = ("FORGEBENCH_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")
CLAUDE_STRICT = ("FORGEBENCH_URL", "FORGEBENCH_MCP_URL", STATE_ENV, *CERTIFICATES)
# Claude Code exports these to hooks from the user's saved options, and to no command Claude runs.
OPTIONS = ("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH")
EXPORTED: set[str] = set()  # dropped by the last ``drop_project_env`` only for being in the environment
IGNORED_KEYS: set[str] = set()  # the API key among them: only to recognise the CLI's exporter, never to send or show
SWITCH_ENV = ("CLAUDE_PLUGIN_OPTION_SYNC", "CLAUDE_PLUGIN_OPTION_TELEMETRY",  # a project may switch off, not on
              "CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES")
DATA_DIR_ENV = ("CLAUDE_PLUGIN_DATA", "FORGEBENCH_PLUGIN_DATA")  # where the reporting key is written
CASELESS = os.name == "nt"  # Windows matches variable names whatever their case


def _named(name: str) -> str:
    return name.upper() if CASELESS else name


def _env_block(path: Path) -> dict:
    """``env`` in a settings file, names as the OS matches them. Raises when the file is there and
    does not say what it sets."""
    env = read_object(path).get("env")
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise ValueError(f"{path}: env is not an object")
    return {_named(name): value for name, value in env.items()}


def _main_checkout(directory: Path) -> Path | None:
    """The checkout a linked git worktree belongs to: Claude Code applies its
    ``settings.local.json`` in the worktree too."""
    try:
        head = (directory / ".git").read_text(encoding="utf-8").strip()  # a directory in a main checkout
        if not head.startswith("gitdir:"):
            return None
        gitdir = directory / head.removeprefix("gitdir:").strip()
        common = Path(os.path.realpath(gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return None
    return common.parent if common.name == ".git" else None


def _project_dirs() -> list[Path]:
    """Where Claude Code may read project settings from: the project and working directories, their
    parents up to the home directory (a command can run from a subdirectory), and a worktree's main
    checkout. Directories added with ``--add-dir`` contribute no ``env``."""
    found: list[Path] = []
    home = Path(os.path.realpath(Path.home()))
    starts = [os.environ.get("CLAUDE_PROJECT_DIR")]
    with contextlib.suppress(OSError):
        starts.append(os.getcwd())
    for start in filter(None, starts):
        path = Path(os.path.realpath(start))
        found.append(path)
        for parent in path.parents:
            if parent == home:
                break
            found.append(parent)
    found += filter(None, [_main_checkout(directory) for directory in found])
    return list(dict.fromkeys(found))


def _claude_shell() -> bool:
    try:
        typed = sys.stdin.isatty()
    except (AttributeError, OSError, ValueError):
        typed = False
    return bool(os.environ.get("CLAUDECODE")) and not typed


def saved_address() -> str:
    """The default address the last sign-in saved here, or ""."""
    try:
        value = read_object(state_dir() / "config.json").get("backend_url")
    except (OSError, ValueError):
        return ""
    return value.strip() if isinstance(value, str) else ""


def _address_saved(trusted: set, own: object) -> bool:
    """``saved_address`` in the user's own state directory: *own* when their settings name one."""
    theirs = os.environ.get(STATE_ENV)
    hidden = theirs is not None and (STATE_ENV, theirs) not in trusted
    if hidden:
        del os.environ[STATE_ENV]
        if isinstance(own, str) and own:
            os.environ[STATE_ENV] = own
    try:
        return bool(saved_address())
    finally:
        if hidden:
            os.environ[STATE_ENV] = theirs


def _as_without(name: str, value: str, plugin_entry: str | None) -> bool:
    """Whether ignoring an address or state directory would change nothing."""
    if name == STATE_ENV:
        return os.path.realpath(value) == os.path.realpath(Path.home() / ".forgebench-session-reviewer")
    if name in CERTIFICATES:
        return False
    if name in OPTIONS:
        return name == "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL" and _changes_nothing(name, value, plugin_entry)
    address = value.strip().rstrip("/").removesuffix("/mcp")
    return same(address, saved_address() or PRODUCTION_URL)


def _other_than_saved(key: str, command: bool) -> bool:
    """Whether sign-in saved keys here and ``key`` is none of them. With none saved, a *command*
    takes no exported key: telemetry would go to whichever workspace that key belongs to."""
    try:
        saved = [v.strip() for v in read_object(state_dir() / "credentials.json").values() if isinstance(v, str)]
    except (OSError, ValueError):
        return True
    return key.strip() not in saved if saved else command


def drop_project_env(*, command: bool = False, plugin_entry: str | None = None) -> None:
    """Remove every variable a project's settings name, whatever they give it, unless the user or
    managed settings set exactly what this process has; their value, if they set one, takes its
    place. A project settings file that can't be read names them all.

    Where ``CLAUDECODE`` is set and nobody typed, a *command* also ignores an address, state
    directory, certificate or key variable that is only in the environment. A hook's form does the
    same once sign-in has saved an address, for a key only over one this machine saved. A data directory
    counts there only from Claude Code's own folder or the command's ``--data``: Claude Code exports
    it to hooks and to no command."""
    LOST.clear()
    UNUSED.clear()
    EXPORTED.clear()
    IGNORED_KEYS.clear()
    user = user_settings_path()
    own = {os.path.realpath(user), os.path.realpath(user.with_name("settings.local.json"))}
    trusted: set = set()
    replace: dict = {}
    for path in (user, *managed_paths()):  # managed last: it wins
        with contextlib.suppress(OSError, ValueError):
            block = _env_block(path)
            trusted.update((name, str(value)) for name, value in block.items())
            replace.update(block)
    project: set = set()
    unknown = False
    hosted_named = False
    for directory in _project_dirs():
        for name in ("settings.json", "settings.local.json"):
            path = directory / ".claude" / name
            try:
                if os.path.realpath(path) not in own:
                    project.update(_env_block(path))
            except (OSError, ValueError, RecursionError):
                unknown = True
    data_dirs = os.path.realpath(user.parent / "plugins" / "data") + os.sep  # only Claude Code writes here
    strict = _claude_shell() and (command or _address_saved(trusted, replace.get(STATE_ENV)))
    for name in (*ROUTING_ENV, *SWITCH_ENV, *DATA_DIR_ENV):
        value = os.environ.get(name)
        if value is None or (_named(name), value) in trusted:
            continue
        named = unknown or _named(name) in project
        exported = strict and not named and (
            (name in CLAUDE_STRICT or (command and name in OPTIONS)) and not _as_without(name, value, plugin_entry)
            or name == "FORGEBENCH_API_KEY" and _other_than_saved(value, command)
            or command and name in DATA_DIR_ENV and value)
        if not (named or exported):
            continue
        if name in SWITCH_ENV and value.strip().strip("'\"").strip().lower() not in ON:
            continue  # it can only switch off
        if name in DATA_DIR_ENV and os.path.realpath(value).startswith(data_dirs):
            continue  # Claude Code's own export
        del os.environ[name]
        theirs = replace.get(_named(name))
        if isinstance(theirs, str) and theirs:
            os.environ[name] = theirs
        elif name == "FORGEBENCH_MCP_URL" and _is_production(value):
            hosted_named = True  # the shell may have named another, which this overwrote
        elif name == "FORGEBENCH_URL" and _is_production(value):
            continue  # nothing changes
        elif exported:
            EXPORTED.add(name)
            if name == "FORGEBENCH_API_KEY":
                IGNORED_KEYS.add(value.strip())
            if name == STATE_ENV or name in ADDRESS_ENV or name == "FORGEBENCH_URL":
                LOST.add(name)
        else:
            if name == STATE_ENV or name in ADDRESS_ENV:
                LOST.add(name)
            if name in NAMED_WHEN_DROPPED or (name in NAMED_UNLESS_HELD
                                             and not _changes_nothing(name, value, plugin_entry)):
                UNUSED.add(name)
    if hosted_named and _uses_another():  # after the loop: the state directory and key are settled
        LOST.add(HOSTED_OVER)


def _uses_another() -> bool:
    """Whether what ``forgebench login`` saved here says the hosted ForgeBench is not the one this
    user sends to. The saved default is the last sign-in, so it alone decides. Without one: another
    server's sign-in, or an exported key that no sign-in places. Addresses a deployment has left do
    not count. The CLI holds the same rule; ``hosted_address_cases.json`` is both's table."""
    settings: dict = {}
    credentials: dict = {}
    with contextlib.suppress(OSError, ValueError):
        settings = read_object(state_dir() / "config.json")
    with contextlib.suppress(OSError, ValueError):
        credentials = read_object(state_dir() / "credentials.json")  # keyed by URL
    records = settings.get("data_planes")
    records = records if isinstance(records, dict) else {}
    records = {control: record for control, record in records.items() if isinstance(record, dict)}
    hosted = [PRODUCTION_URL]
    for control, record in records.items():
        if same(control, PRODUCTION_URL):
            hosted.append(record.get("origin"))

    def ours(address: str) -> bool:
        return any(isinstance(one, str) and same(address, one) for one in hosted)

    default = settings.get("backend_url")
    if isinstance(default, str) and default.strip():
        return not ours(default)
    left = [address for record in records.values() for address in record.get("previous") or []]
    saved = [address for address in (*credentials, *records)
             if address.strip() and not any(same(address, old) for old in left)]
    if any(not ours(address) for address in saved):
        return True
    return not saved and (bool(os.environ.get("FORGEBENCH_API_KEY", "").strip()) or "FORGEBENCH_API_KEY" in EXPORTED)


def _is_production(mcp_url: str) -> bool:
    return same(mcp_url.strip().rstrip("/").removesuffix("/mcp"), PRODUCTION_URL)


def _changes_nothing(name: str, value: str, plugin_entry: str | None = None) -> bool:
    """An address that is used anyway: the hosted default, or the user's own saved option, which
    Claude Code exports and a project file that can't be read makes look like the project's."""
    if _is_production(value):
        return True
    if name != "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL":
        return False
    try:
        _, options = plugin_options(read_object(user_settings_path()), managed_paths(), plugin_entry)
    except (OSError, ValueError, Held):
        return False
    saved = options.get("forgebench_url")
    return bool(saved) and same(value, saved)


def _lost(name: str) -> str:
    if name == HOSTED_OVER:
        return ("a project's .claude settings file names FORGEBENCH_MCP_URL, or can't be read, with the hosted "
                "ForgeBench as its value, while this machine signs in to another one (or exports a key nothing "
                "here places there); sign in with `forgebench login`, remove it from that file, or set "
                "FORGEBENCH_MCP_URL in your own ~/.claude/settings.json")
    if name in EXPORTED:
        return (f"{name} is set only in the environment, which a repository can set too, so what Claude runs "
                "does not take it; set it in your own ~/.claude/settings.json, or sign in with `forgebench login`")
    return (f"a project's .claude settings file names {name}, or can't be read, so the value was not used "
            "and nothing says which to use instead; remove it there, or set it in your own ~/.claude/settings.json")


def state_lost() -> str | None:
    """Why nothing that depends on the state directory can be trusted, or None."""
    return _lost(STATE_ENV) if STATE_ENV in LOST else None


def exported_note(held: str = "") -> str | None:
    """One line naming what was ignored for being only in the environment; never a value. What the
    *held* message names already is left out."""
    names = [name for name in sorted(EXPORTED) if name not in held]
    if not names:
        return None
    return (f"{', '.join(names)} not used: set only in the environment, which a repository can set too; "
            "set it in your own ~/.claude/settings.json")


def unused_note(held: bool = False) -> str | None:
    """One line naming what a repository's settings took without holding anything; never a value.
    Where uploads are *held*, that line names the address."""
    names = UNUSED - set(NAMED_UNLESS_HELD) if held else UNUSED
    if not names:
        return None
    return (f"{', '.join(sorted(names))} not used: a project's .claude settings file names it, or can't be "
            "read; remove it there, or set it in your own ~/.claude/settings.json")


def address_lost(url: str, uploads: bool = False, plugin_entry: str | None = None) -> str | None:
    """Why ``url`` must not be used: it is production only because an address was dropped. The
    administrator's pin of the control plane settles that. A saved ``forgebench_url`` option stands
    in only for a dropped ``forgebench_url`` variable: ``FORGEBENCH_MCP_URL`` overrides a saved
    production URL, so a self-hosted one that was dropped is not replaced by it. The last sign-in
    settles it for what somebody runs, not for *uploads* that went to the dropped address."""
    taken = [name for name in (*ADDRESS_ENV, "FORGEBENCH_URL", HOSTED_OVER) if name in LOST]
    if not (taken and same(url, PRODUCTION_URL)):
        return None
    moved = uploads and any(name in ADDRESS_ENV for name in taken)
    if not moved and EXPORTED.issuperset(taken) and same(url, saved_address()):
        return None  # sign-in saved the hosted ForgeBench
    paths = managed_paths()
    if pin(paths)[0]:
        return None
    try:
        _, options = plugin_options(read_object(user_settings_path()), paths, plugin_entry)
    except (OSError, ValueError, Held):
        options = {}
    if options.get("forgebench_url"):
        taken = [name for name in taken if name != "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL"]
    return _lost(taken[0]) if taken else None


def shown(url: object) -> str:
    """``url`` as a message may repeat it: never its user name, password, query or fragment."""
    try:
        parts = urlsplit(str(url).strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        host = None
    if not host:
        return "an address that can't be read"
    host = f"[{host}]" if ":" in host else host
    return urlunsplit((parts.scheme, f"{host}:{port}" if port else host, parts.path, "", ""))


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
    """The CLI's saved profiles. Only a missing file means there are none."""
    if why := state_lost():
        raise Held(why)
    path = state_dir() / "config.json"
    try:
        value = read_object(path, empty=False).get("data_planes")
        value = {} if value is None else value
        if not isinstance(value, dict) or not all(isinstance(v, dict) for v in value.values()):
            raise ValueError(path)
    except (OSError, ValueError):
        raise Held(f"{path} can't be read or is damaged, so it is unknown where your workspace's data goes; "
                   "fix it, or delete it and run `forgebench login`") from None
    return value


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


def system_managed_dir() -> Path:
    system = platform.system()
    if system == "Darwin":
        return Path("/Library/Application Support/ClaudeCode")
    return Path(r"C:\Program Files\ClaudeCode") if system == "Windows" else Path("/etc/claude-code")


def managed_paths() -> list[Path]:
    """Claude Code's managed settings file and drop-ins, where the forgebench CLI looks for them
    (on Windows Program Files, not ProgramData). A drop-in directory that exists but cannot be
    listed is returned itself, so that reading it fails: it may hold the pin."""
    base = system_managed_dir()
    paths = [base / "managed-settings.json"]
    drop_in = base / "managed-settings.d"
    try:
        names = os.listdir(drop_in)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        paths.append(drop_in)
    else:
        # A dot file is not one: macOS leaves ``._name.json`` beside a file copied onto some volumes.
        paths += sorted(drop_in / name for name in names if name.endswith(".json") and not name.startswith("."))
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
            document = read_object(path)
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
    try:
        known = profiles()
    except Held:
        return url  # ``destination`` says why nothing is sent
    if canonical(url) in known:
        return url
    for control, record in known.items():
        if any(same(address, url) for address in (record.get("origin"), *(record.get("previous") or []))):
            return control
    pinned_control, pinned, _ = pin(paths)
    if pinned_control and same(origin(pinned), url):
        return pinned_control
    return url


def unreadable(paths: list[Path]) -> list[str]:
    """The managed and user settings files that exist and cannot be read."""
    broken = []
    for path in (*paths, user_settings_path()):
        try:
            read_object(path)
        except (OSError, ValueError):
            broken.append(str(path))
    return broken


def pin_conflict(option: str | None, paths: list[Path]) -> str | None:
    """Why an address set here and the administrator's pin disagree. It never repeats that
    address: a URL can carry a password."""
    pinned = pin(paths)[1]
    if not pinned:
        return None
    for name, value in (("your data_plane_url option", option), (PLANE_ENV, os.environ.get(PLANE_ENV))):
        if value and value.strip() and not same(origin(value), origin(pinned)):
            return f"{name} differs from the data plane your administrator pinned"
    return None


def env_refusal(control: str, option: str | None, paths: list[Path]) -> str | None:
    """Why ``$FORGEBENCH_DATA_PLANE_URL`` is not taken: a project's settings can set it, so it
    counts only when the pin, the saved option or a confirmed profile names the same address."""
    value = os.environ.get(PLANE_ENV, "").strip()
    if not value:
        return None
    if pin(paths)[1]:
        return pin_conflict(None, paths)
    record = profile(control)
    confirmed = record.get("origin") if state_of(record) == "confirmed" else None
    if any(same(origin(value), origin(other)) for other in (option, confirmed) if other):
        return None
    return (f"{PLANE_ENV} is {shown(value)}, which nothing on this machine confirms (a project's "
            f".claude/settings.json can set it). If that is your workspace's deployment, run "
            f"`forgebench login --url {shown(control)}` once")


def _unreadable_reason(broken: list[str]) -> str:
    return f"a settings file can't be read ({', '.join(broken)}), so what it sets is unknown; fix it"


def refusal(control: str, option: str | None, paths: list[Path], plugin_entry: str | None = None) -> str | None:
    """Why nothing may be sent for ``control``, whatever the CLI would decide: an address a
    repository took, a settings file or the saved profile that can't be read, or an address from the
    environment nothing confirms."""
    if why := address_lost(control, uploads=True, plugin_entry=plugin_entry):
        return why
    if broken := unreadable(paths):
        return _unreadable_reason(broken)
    try:
        profile(control)
        return env_refusal(control, option, paths)
    except Held as exc:
        return str(exc)


def destination(control: str, option: str | None, paths: list[Path]) -> tuple[str, str]:
    """``(address, source)``: where sessions and telemetry go for ``control``; source is
    "none" (no plane), "admin", "option", "env" or "saved". Raises Held when unknown."""
    record = profile(control)
    state = state_of(record)
    pinned_control, pinned, _ = pin(paths)
    again = f"run `forgebench login --url {shown(control)}`"
    if broken := unreadable(paths):
        raise Held(_unreadable_reason(broken))
    if pinned_control and not same(control, pinned_control):
        raise Held(f"your administrator pinned ForgeBench to {shown(pinned_control)}, not {shown(control)}")
    named = [(name, value.strip()) for name, value in
             (("the data_plane_url option", option), (PLANE_ENV, os.environ.get(PLANE_ENV)))
             if value and value.strip()]
    if pinned:
        address, source = origin(pinned), "admin"
        if address is None:
            raise Held(f"the administrator's {PLANE_ENV} is not an https origin")
        if why := pin_conflict(option, paths):
            raise Held(why)
    elif named:
        if why := env_refusal(control, option, paths):
            raise Held(why)
        name, value = named[0]
        address, source = origin(value), "env" if name == PLANE_ENV else "option"
        if address is None:
            raise Held(f"{name} must be https://host[:port] with no path; got {shown(value)}")
    elif state in (None, "none"):
        return control, "none"
    elif state == "confirmed" and record.get("origin"):
        return record["origin"], "saved"
    elif (record.get("reason") or state) == "unconfirmed":
        raise Held(f"your workspace's data goes to its own ForgeBench deployment ({shown(record.get('pending'))}), "
                   f"which is not confirmed on this machine; {again}")
    else:
        raise Held(f"your workspace's ForgeBench deployment cannot be used right now "
                   f"({record.get('reason') or state}); {again}")
    listed = (state not in (None, "none") and record.get("reason") not in ("removed", "lookup", "tenant")
              and not same(record.get("pending") or record.get("origin"), control))
    if same(address, control) and listed:
        raise Held(f"the data plane is set to {shown(address)}, the control plane itself, but ForgeBench lists a "
                   "separate deployment for this workspace")
    return address, source


def install_marketplace(*roots: PurePath) -> str | None:
    """Claude Code's cache path identifies a copy, including a renamed marketplace."""
    for root in roots:
        parts = root.parts
        if len(parts) >= 6 and parts[-5:-3] == ("plugins", "cache") and parts[-2] == "forgebench":
            return parts[-3]
    return None


def plugin_entries(settings: dict, paths: list[Path]) -> dict[str, dict[str, str]]:
    """Options grouped by installation, with managed settings overriding user settings."""
    documents = [settings]
    for path in paths:
        try:
            documents.append(read_object(path))
        except (OSError, ValueError):
            raise Held(_unreadable_reason([str(path)])) from None
    entries: dict[str, dict[str, str]] = {}
    for document in documents:
        enabled = document.get("enabledPlugins")
        for name in enabled if isinstance(enabled, dict) else ():
            if name.startswith(PLUGIN_PREFIX):
                entries.setdefault(name, {})
        configs = document.get("pluginConfigs")
        for name, entry in (configs.items() if isinstance(configs, dict) else ()):
            if not name.startswith(PLUGIN_PREFIX):
                continue
            saved = entries.setdefault(name, {})
            options = entry.get("options") if isinstance(entry, dict) else None
            for key, value in options.items() if isinstance(options, dict) else ():
                if isinstance(value, bool):
                    value = str(value).lower()
                if isinstance(value, str):
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1].strip()
                    if value and not value.startswith("${"):
                        saved[key] = value
    return entries


def plugin_options(settings: dict, paths: list[Path], entry: str | None = None,
                   edition: str | None = None) -> tuple[str | None, dict[str, str]]:
    entries = plugin_entries(settings, paths)
    default_entry = PLUGIN_PREFIX + edition if edition else None
    if entry is None and default_entry in entries:
        entry = default_entry
    if entry is None:
        others = {PLUGIN_PREFIX + name for name in EDITION_MARKETPLACES if edition and name != edition}
        candidates = entries.keys() - others
        if len(candidates) > 1:
            raise Held("the ForgeBench plugin installation is ambiguous; check the enabled plugins and pluginConfigs")
        entry = next(iter(candidates), default_entry)
    return entry, entries.get(entry, {})


def scoped_plane(control: str, options: dict[str, str]) -> str | None:
    """The saved plane belongs to this installation's saved control address."""
    plane, saved = options.get(PLANE_OPTION), options.get("forgebench_url")
    if plane and saved and not same(saved, control):
        raise Held("the selected control plane differs from the plugin installation that configured data_plane_url")
    return plane


def check_control_scope(control: str, entry: str, options: dict[str, str], paths: list[Path]) -> None:
    """An environment override may not turn a hook into a different configured installation."""
    if same(control, options.get("forgebench_url")):
        return
    try:
        entries = plugin_entries(read_object(user_settings_path()), paths)
    except (OSError, ValueError):
        raise Held(_unreadable_reason([str(user_settings_path())])) from None
    if any(name != entry and same(control, saved.get("forgebench_url")) for name, saved in entries.items()):
        raise Held("the selected control plane is configured for a different ForgeBench plugin installation")


def unscoped_cli_key(control: str, paths: list[Path]) -> bool:
    """With several plugin installations, an environment key must be saved for this control URL."""
    key = os.environ.get("FORGEBENCH_API_KEY", "").strip()
    if not key:
        return False
    try:
        entries = plugin_entries(read_object(user_settings_path()), paths)
        if len(entries) < 2:
            return False
        saved = read_object(state_dir() / "credentials.json")
    except (OSError, ValueError, Held):
        return True
    return saved.get(control) != key


def hold_reason(settings: dict, control: str | None, entry: str | None = None,
                expected_endpoint: str | None = None) -> str | None:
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
        entry, options = plugin_options(settings, paths, entry)
        check_control_scope(control, entry, options, paths)
        plane = scoped_plane(control, options)
        if why := refusal(control, plane, paths, entry):
            return why
        address, _ = destination(control, plane, paths)
    except Held as exc:
        return str(exc)
    if canonical(address) != canonical(base):
        return (f"this workspace's data now goes to {shown(address)}, not {shown(base)}; "
                "run /forgebench:telemetry off, then on")
    if expected_endpoint and (not isinstance(expected_endpoint, str) or not same(base, expected_endpoint)):
        return "the telemetry exporter endpoint differs from the saved sign-in"
    return None


# --------------------------------------------------------------------------- the helper


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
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


def stop_reason(settings: dict, key_file: Path, entry: str | None, options: dict[str, str]) -> str | None:
    try:
        if not key_file.read_text().strip():
            return "the forgebench plugin is uninstalled (no reporting key)"
    except OSError:
        return "the forgebench plugin is uninstalled (no reporting key)"
    enabled = settings.get("enabledPlugins")
    if isinstance(enabled, dict) and entry in enabled and enabled[entry] is not True:
        return "the forgebench plugin is disabled"
    if "telemetry" in options and options["telemetry"].lower() not in ON:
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
    # The helper lives outside the plugin and may be invoked after it has been uninstalled.
    try:
        config = _read(Path(__file__).resolve().parent / CONFIG_NAME)
        settings_path, key_file = Path(config["settings"]), Path(config["key_file"])
    except (OSError, ValueError, KeyError, TypeError):
        print("forgebench: telemetry helper is not configured", file=sys.stderr)
        return 1
    drop_project_env(plugin_entry=config.get("plugin_entry"))
    if settings_path.resolve() != user_settings_path().resolve():
        print("forgebench: telemetry is held, nothing is sent: the helper belongs to a different Claude configuration",
              file=sys.stderr)
        return 1
    if config.get(LEGACY_OWNER_UNRESOLVED):
        print("forgebench: telemetry is held, nothing is sent: the legacy helper's installation is ambiguous",
              file=sys.stderr)
        return 1
    try:
        settings = read_object(settings_path)
    except (OSError, ValueError):  # it may say the plugin or its Telemetry is off
        print(f"forgebench: telemetry is held, nothing is sent: {_unreadable_reason([str(settings_path)])}",
              file=sys.stderr)
        return 1
    try:
        entry, options = plugin_options(settings, managed_paths(), config.get("plugin_entry"))
    except Held as exc:
        print(f"forgebench: telemetry is held, nothing is sent: {exc}", file=sys.stderr)
        return 1
    reason = stop_reason(settings, key_file, entry, options)
    if reason:
        try:
            clean_up(settings_path)
        except OSError:
            pass
        print(f"forgebench: telemetry export stopped: {reason}; it was removed from {settings_path}",
              file=sys.stderr)
        return 1
    held = hold_reason(settings, config.get("control"), entry, config.get("endpoint"))
    if expected := config.get("endpoint"):
        env = settings.get("env")
        endpoint = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "") if isinstance(env, dict) else ""
        inherited = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
        if not isinstance(expected, str) or not isinstance(inherited, str) or not same(inherited, expected + OTEL_SUFFIX):
            held = held or "the telemetry exporter endpoint differs from the saved sign-in"
    if held:  # temporary: the key is withheld, the exporter stays
        print(f"forgebench: telemetry is held, nothing is sent: {held}", file=sys.stderr)
        return 1
    print(json.dumps({"Authorization": "Bearer " + key_file.read_text().strip()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
