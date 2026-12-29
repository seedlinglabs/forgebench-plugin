"""Tests for the plugin's sync hooks: ``hooks/hooks.json``, ``userConfig``,
``.mcp.json`` and ``scripts/forgebench_sync_launcher.py``.

The manifest tests pin the shape Claude Code reads (exec-form hooks, only the
three default sync hooks, URL, CLI path, sync switch and MCP URL from
``userConfig``, production defaults). The launcher tests run the script the way a hook does, as a
subprocess, against a fake CLI that records what it received and writes marker
files: the launcher must return well inside the 1.5 s SessionEnd budget, hand
the hook payload to the CLI on stdin, and leave the CLI running after the
hook's whole process tree is killed (a double fork, not just a new session).
With sync off, or without fork/setsid, it must exit before reading the payload
or starting anything.

POSIX only: the Windows detach is follow-up #1146 (#1060).

Run: ``python3 -m pytest packages/forgebench-plugin/tests`` (Python >= 3.10, pytest).
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
LAUNCHER = PLUGIN / "scripts" / "forgebench_sync_launcher.py"
SHIM = HERE / "managed_shim.py"  # the only way to move the managed-settings directory
# Not install-dialog options: Claude Code saves them in settings and never exports them.
SAVED_ONLY = ("FORGEBENCH_URL", "FORGEBENCH_CLI_PATH", "DATA_PLANE_URL")
HOOK_BUDGET = 1.5  # seconds: the fixed SessionEnd budget for plugin hooks
PROD_URL = "https://api.forgebench.ai"

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX detach only; Windows is tracked in #1060")


def _json(rel: str) -> dict:
    return json.loads((PLUGIN / rel).read_text(encoding="utf-8"))


SETTING_HOOK = {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py",
                "args": ["setting"], "timeout": 20}
WAIT_HOOK = {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py",
             "args": ["wait-sign-in"], "asyncRewake": True, "timeout": 360}
ANNOUNCE_HOOK = {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py",
                 "args": ["announce"], "timeout": 10}
# FB-2166: each turn's trace, sent from the transcript on Stop and SessionEnd (detached).
TRACES_HOOK = {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_traces.py",
               "args": ["hook"], "timeout": 10}
TELEMETRY_HOOKS = (SETTING_HOOK, WAIT_HOOK, ANNOUNCE_HOOK, TRACES_HOOK)



def _hook_entries() -> dict[str, list[dict]]:
    """event -> flat list of {matcher, hook} for every sync hook in hooks.json (the Telemetry
    setting hook is checked on its own)."""
    out: dict[str, list[dict]] = {}
    for event, groups in _json("hooks/hooks.json")["hooks"].items():
        out[event] = [
            {"matcher": group.get("matcher"), "hook": hook} for group in groups for hook in group["hooks"]
            if hook not in TELEMETRY_HOOKS
        ]
        if not out[event]:
            del out[event]
    return out


def test_session_start_applies_the_telemetry_setting():
    groups = _json("hooks/hooks.json")["hooks"]
    hooks = [hook for event, gs in groups.items() for g in gs for hook in g["hooks"] if hook == SETTING_HOOK]
    assert hooks == [SETTING_HOOK]
    assert SETTING_HOOK in [h for g in groups["SessionStart"] for h in g["hooks"]]
    # Sign-in done: a background SessionStart hook wakes the session with the outcome; a prompt
    # only ever shows an outcome not yet shown (it never starts a sign-in).
    assert WAIT_HOOK in [h for g in groups["SessionStart"] for h in g["hooks"]]
    assert [h for g in groups["UserPromptSubmit"] for h in g["hooks"]] == [ANNOUNCE_HOOK]
    script = PLUGIN / "scripts" / "forgebench_otel.py"
    assert os.access(script, os.X_OK) and script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


def test_traces_hook_runs_on_stop_and_session_end_only():
    groups = _json("hooks/hooks.json")["hooks"]
    where = sorted(event for event, gs in groups.items() for g in gs for hook in g["hooks"] if hook == TRACES_HOOK)
    assert where == ["SessionEnd", "Stop"]
    assert [h for g in groups["Stop"] for h in g["hooks"]] == [TRACES_HOOK]  # no sync on Stop
    script = PLUGIN / "scripts" / "forgebench_traces.py"
    assert os.access(script, os.X_OK) and script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


# --- manifests -----------------------------------------------------------------------------------


def test_only_the_three_default_sync_hooks():
    entries = _hook_entries()
    assert set(entries) == {"SessionStart", "SessionEnd", "PostToolUse"}  # no sync on Stop (--on-stop) etc.
    for event, [entry] in entries.items():
        assert entry["matcher"] == ("Skill" if event == "PostToolUse" else None), event
    flat = json.dumps(_json("hooks/hooks.json"))
    for forbidden in ("--on-stop", "task_context", "task-context", "session_association", "session-association"):
        assert forbidden not in flat, forbidden


def test_hooks_are_exec_form_and_call_the_launcher():
    for event, [entry] in _hook_entries().items():
        hook = entry["hook"]
        assert hook["type"] == "command", event
        assert hook["command"] == "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_sync_launcher.py", event
        # Exec form: arguments are a list, not a shell string.
        # No ${user_config.*} args: options arrive as CLAUDE_PLUGIN_OPTION_* env vars, so a host
        # that drops empty arguments cannot shift anything.
        assert hook["args"] == ["sync", "--quiet"], event
        assert set(hook) == {"type", "command", "args"}, event
    assert LAUNCHER.is_file() and os.access(LAUNCHER, os.X_OK), "the hook command must be executable"
    assert LAUNCHER.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


def test_install_dialog_asks_only_sync_and_url_defaults_live_beside_the_manifest():
    plugin = _json(".claude-plugin/plugin.json")
    config = plugin["userConfig"]
    assert set(config) == {"sync", "telemetry", "transcript_traces"}  # on/off rows only; URLs are not install questions
    assert config["telemetry"]["type"] == "boolean" and config["telemetry"]["default"] is False  # opt-in
    # FB-2166: full-transcript traces are a separate opt-in on top of telemetry
    assert config["transcript_traces"]["type"] == "boolean" and config["transcript_traces"]["default"] is False
    assert config["sync"]["type"] == "boolean" and config["sync"]["default"] is True  # D15: on for compatibility
    defaults = _json(".claude-plugin/defaults.json")
    assert defaults == {"forgebench_url": PROD_URL, "forgebench_cli_path": "forgebench", "mcp_url": f"{PROD_URL}/mcp",
                        "marketplace": "forgebench"}
    for key, option in config.items():
        assert option["type"] in {"string", "boolean"} and option["title"] and option["description"], key
        assert option.get("required") is False, key
        assert not option.get("sensitive"), f"{key}: Track B needs no sensitive option (keep it out of the keychain)"
    # Hooks live in hooks/hooks.json and the server in .mcp.json, found at their default paths.
    for field in ("hooks", "mcpServers"):
        assert field not in plugin, field
    # Any ${user_config.KEY} the plugin uses must be declared (currently none: hooks read env, MCP is literal).
    used = set()
    for rel in ("hooks/hooks.json", ".mcp.json"):
        text = (PLUGIN / rel).read_text(encoding="utf-8")
        used |= {part.split("}")[0] for part in text.split("${user_config.")[1:]}
    assert used <= set(config) and not used  # options reach hooks via CLAUDE_PLUGIN_OPTION_* env, not args


def test_mcp_json_url_is_the_literal_production_url():
    servers = _json(".mcp.json")["mcpServers"]
    assert list(servers) == ["forgebench"]
    # Literal: the Claude desktop app does not apply userConfig defaults, so a ${user_config.*} ref resolves empty.
    assert servers["forgebench"] == {"type": "http", "url": f"{PROD_URL}/mcp"}
    for rel in (".mcp.json", "hooks/hooks.json", ".claude-plugin/plugin.json"):
        assert "dev.forgebench.ai" not in (PLUGIN / rel).read_text(encoding="utf-8"), rel


# --- launcher ------------------------------------------------------------------------------------


@pytest.fixture
def fake_cli(tmp_path: Path):
    """A CLI that records argv and stdin, lingers ``$FAKE_CLI_SECONDS`` and then writes ``done``."""
    script = tmp_path / "fake-forgebench"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            printf '%s\\n' "$*" > "{tmp_path}/argv"
            cat > "{tmp_path}/stdin"
            touch "{tmp_path}/started"
            sleep "${{FAKE_CLI_SECONDS:-0}}"
            touch "{tmp_path}/done"
            """
        )
    )
    script.chmod(0o755)
    return script


def _wait_for(path: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.02)
    return path.exists()


def _run_launcher(
    cli: str,
    *,
    sync: str = "true",
    payload: bytes = b"",
    seconds: float = 0,
    env: dict | None = None,
    url: str = "https://x.test",
    args: list[str] | None = None,
):
    started = time.monotonic()
    forwarded = args if args is not None else ["sync", "--quiet", "--url", url]
    result = subprocess.run(  # pipes: the run only returns once every holder of them has let go
        [sys.executable, str(LAUNCHER), sync, cli, *forwarded],
        input=payload,
        capture_output=True,
        env={**_clean_env(), "FAKE_CLI_SECONDS": str(seconds), **(env or {})},
        timeout=30,
    )
    return result, time.monotonic() - started


def _descendants(root: int) -> list[int]:
    rows = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
    children: dict[int, list[int]] = {}
    for line in rows.splitlines():
        pid, ppid = (int(x) for x in line.split())
        children.setdefault(ppid, []).append(pid)
    found, queue = [], [root]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


@posix_only
def test_launcher_returns_at_once_silently_and_passes_args_and_payload(fake_cli, tmp_path):
    payload = b'{"hook_event_name": "SessionEnd", "session_id": "abc"}'
    result, elapsed = _run_launcher(str(fake_cli), payload=payload, seconds=3)
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    assert elapsed < HOOK_BUDGET - 0.5, f"launcher took {elapsed:.2f}s with the CLI still running"
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://x.test"
    assert (tmp_path / "stdin").read_bytes() == payload
    assert not (tmp_path / "done").exists(), "the CLI should still be running when the launcher has returned"


# The "hook" of the survival test: it runs the launcher in-process, but the original process never gets to
# exit (Claude Code is cancelling it before it returns), so the tree kill lands while it is still alive.
HOOK_STILL_RUNNING = """
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
hook_pid, real_exit = os.getpid(), os._exit
def exit_unless_hook(code):
    if os.getpid() == hook_pid:
        time.sleep(60)
    real_exit(code)
os._exit = exit_unless_hook
launcher.main(sys.argv[2:])
"""


@posix_only
def test_sync_survives_the_hook_process_tree_being_killed(fake_cli, tmp_path):
    hook = subprocess.Popen(
        [sys.executable, "-c", HOOK_STILL_RUNNING, str(LAUNCHER), "true", str(fake_cli), "sync"],
        stdin=subprocess.DEVNULL,
        env={**os.environ, "FAKE_CLI_SECONDS": "1.5"},
        start_new_session=True,
    )
    try:
        assert _wait_for(tmp_path / "started", 5), "the CLI never started"
        assert not (tmp_path / "done").exists()
        assert hook.poll() is None, "the hook must still be running when it is cancelled"
        # What Claude Code does to a cancelled hook: SIGTERM the process and every descendant.
        # A child started with start_new_session alone is still a descendant, so it dies here.
        for pid in [hook.pid, *_descendants(hook.pid)]:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        hook.wait(timeout=5)
        # The double fork reparented the CLI's launcher to init: it is no longer a descendant, so it finished.
        assert _wait_for(tmp_path / "done", 10), "the sync was killed with the hook's process tree"
    finally:
        if hook.poll() is None:
            hook.kill()
            hook.wait()


@posix_only
def test_launcher_never_fails_the_hook(tmp_path):
    for cli in (str(tmp_path / "missing"), "forgebench-does-not-exist", ""):
        result, elapsed = _run_launcher(cli, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
        assert result.returncode == 0 and result.stdout == b"" and result.stderr == b"", cli
        assert elapsed < HOOK_BUDGET, cli
    for argv in ([], ["true"]):
        result = subprocess.run([sys.executable, str(LAUNCHER), *argv], capture_output=True, timeout=10)
        assert result.returncode == 0 and result.stdout == b"" and result.stderr == b"", argv


@posix_only
@pytest.mark.parametrize("sync", ["false", "False", "0", "off", "maybe"])
def test_sync_off_never_starts_the_cli(fake_cli, tmp_path, sync):
    """Off, empty or unrecognised (fail closed: no upload without a clear yes)."""
    result, elapsed = _run_launcher(str(fake_cli), sync=sync, payload=b'{"session_id": "abc"}')
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    assert elapsed < HOOK_BUDGET
    time.sleep(0.5)
    assert not (tmp_path / "argv").exists() and not (tmp_path / "started").exists()


@pytest.mark.parametrize("sync", ["true", "True", "1", "", "${user_config.sync}"])
def test_sync_on_values(sync):
    assert _load_launcher().sync_enabled(sync)


def _load_launcher():
    spec = importlib.util.spec_from_file_location("forgebench_sync_launcher", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _must_not_run(*_args, **_kwargs):
    raise AssertionError("the launcher went past its early exit")


@pytest.mark.parametrize("missing", ["fork", "setsid"])
def test_without_fork_or_setsid_exits_before_reading_or_forking(monkeypatch, capsys, missing):
    """Windows has neither; checking both before the first fork keeps a missing setsid
    from raising AttributeError (which ``except OSError`` would not catch) in a forked child."""
    launcher = _load_launcher()
    monkeypatch.delattr(launcher.os, missing, raising=False)
    for name in ("fork", "setsid"):
        if name != missing:
            monkeypatch.setattr(launcher.os, name, _must_not_run, raising=False)
    monkeypatch.setattr(launcher, "read_payload", _must_not_run)
    monkeypatch.setattr(launcher.subprocess, "run", _must_not_run)
    assert launcher.main(["true", "forgebench", "sync", "--quiet"]) == 0
    assert capsys.readouterr() == ("", "")


@posix_only
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.test/", "https://x.test"),
        ("https://x.test///", "https://x.test"),
        ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
        ("http://localhost:8000", "http://localhost:8000"),
    ],
)
def test_url_is_normalised_before_upload(fake_cli, tmp_path, url, expected):
    result, _ = _run_launcher(fake_cli.as_posix(), url=url)
    assert result.returncode == 0 and result.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == f"sync --quiet --url {expected}"


@posix_only
@pytest.mark.parametrize("url", ["http://x.test", "http://10.0.0.5:8000", "ftp://x.test", "x.test", "https://"])
def test_insecure_or_invalid_url_uploads_nothing(fake_cli, tmp_path, url):
    result, _ = _run_launcher(fake_cli.as_posix(), url=url, payload=b'{"session_id": "abc"}')
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
@pytest.mark.parametrize(
    "args",
    [
        ["sync", "--quiet", "--u", "http://evil.test"],
        ["sync", "--quiet", "--ur", "http://evil.test"],
        ["sync", "--quiet", "--u=http://evil.test"],
        ["sync", "--quiet", "--ur=http://evil.test"],
    ],
)
def test_abbreviated_insecure_url_uploads_nothing(fake_cli, tmp_path, args):
    result, _ = _run_launcher(fake_cli.as_posix(), args=args, payload=b'{"session_id": "abc"}')
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
def test_abbreviated_separate_value_url_is_normalised_before_upload(fake_cli, tmp_path):
    result, _ = _run_launcher(fake_cli.as_posix(), args=["sync", "--quiet", "--ur", "https://x.test/"])
    assert result.returncode == 0 and result.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --ur https://x.test"


@posix_only
def test_abbreviated_equals_form_url_is_normalised_before_upload(fake_cli, tmp_path):
    result, _ = _run_launcher(fake_cli.as_posix(), args=["sync", "--quiet", "--ur=https://x.test/"])
    assert result.returncode == 0 and result.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --ur=https://x.test"


@posix_only
def test_equals_form_insecure_url_uploads_nothing(fake_cli, tmp_path):
    result, _ = _run_launcher(
        fake_cli.as_posix(), args=["sync", "--quiet", "--url=http://x.test"], payload=b'{"session_id": "abc"}'
    )
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
def test_equals_form_url_is_normalised_before_upload(fake_cli, tmp_path):
    result, _ = _run_launcher(fake_cli.as_posix(), args=["sync", "--quiet", "--url=https://x.test/"])
    assert result.returncode == 0 and result.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url=https://x.test"


@posix_only
def test_last_of_two_url_options_is_validated_too(fake_cli, tmp_path):
    args = ["sync", "--quiet", "--url", "https://x.test", "--url", "http://evil.test"]
    result, _ = _run_launcher(fake_cli.as_posix(), args=args, payload=b'{"session_id": "abc"}')
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
def test_managed_env_url_is_the_fallback_when_the_option_is_still_production(fake_cli, tmp_path):
    env = {"FORGEBENCH_MCP_URL": "https://staging.forgebench.test/mcp"}
    _run_launcher(fake_cli.as_posix(), url=PROD_URL, env=env)
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://staging.forgebench.test"


@posix_only
def test_explicit_url_beats_the_env_fallback(fake_cli, tmp_path):
    env = {"FORGEBENCH_MCP_URL": "https://staging.forgebench.test/mcp"}
    _run_launcher(fake_cli.as_posix(), url="https://own.test", env=env)
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://own.test"


@posix_only
@pytest.mark.parametrize("args", [["sync", "--quiet", "--url", ""], ["sync", "--quiet", "--url", "${user_config.forgebench_url}"], ["sync", "--quiet", "--url"]])
def test_empty_url_falls_back_to_the_manifest_default(fake_cli, tmp_path, args):
    _run_launcher(fake_cli.as_posix(), args=args)
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == f"sync --quiet --url {PROD_URL}"


@posix_only
def test_empty_url_in_a_staged_dev_edition_uses_the_dev_url_not_prod(fake_cli, tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "scripts").mkdir()
    (plugin / ".claude-plugin/plugin.json").write_text(json.dumps(_json(".claude-plugin/plugin.json")))
    defaults = _json(".claude-plugin/defaults.json")
    defaults["forgebench_url"] = "https://api.dev.forgebench.ai"
    (plugin / ".claude-plugin/defaults.json").write_text(json.dumps(defaults))
    for name in ("forgebench_sync_launcher.py", "forgebench_otel_headers.py"):  # it imports the address rules
        (plugin / "scripts" / name).write_text((LAUNCHER.parent / name).read_text())
    monkeypatch.setattr(sys.modules[__name__], "LAUNCHER", plugin / "scripts/forgebench_sync_launcher.py")
    _run_launcher(fake_cli.as_posix(), url="")
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://api.dev.forgebench.ai"


@posix_only
def test_production_default_stays_production_without_the_env(fake_cli, tmp_path):
    _run_launcher(fake_cli.as_posix(), url=PROD_URL + "/", env={"FORGEBENCH_MCP_URL": ""})
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == f"sync --quiet --url {PROD_URL}"


def _clean_env() -> dict:
    """The inherited env minus every variable the launcher reads."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_PLUGIN_OPTION_", "FORGEBENCH_"))}
    # No real settings or profile leak in: they are read from these (absent) directories.
    env["CLAUDE_CONFIG_DIR"] = "/nonexistent/forgebench-test/claude"
    env["FORGEBENCH_STATE_DIR"] = "/nonexistent/forgebench-test/state"
    env.pop("CLAUDE_PROJECT_DIR", None)
    return env


def _saved(env: dict) -> dict:
    """Move the options Claude Code does not export from ``env`` into the user settings file,
    where a rollout kit or ``claude plugin configure`` saves them."""
    named = {name.lower(): env.pop(f"CLAUDE_PLUGIN_OPTION_{name}") for name in SAVED_ONLY
             if f"CLAUDE_PLUGIN_OPTION_{name}" in env}
    named = {key: value for key, value in named.items() if value}
    if not named:
        return env
    if env["CLAUDE_CONFIG_DIR"].startswith("/nonexistent"):
        env["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="forgebench-claude-")
    path = Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    entry = document.setdefault("pluginConfigs", {}).setdefault("forgebench@forgebench", {})
    entry["options"] = {**entry.get("options", {}), **named}
    path.write_text(json.dumps(document))
    return env


def _run_hook(extra_env: dict, args=("sync", "--quiet"), cwd=None, exported: dict | None = None):
    """``exported``: variables set as they are, not saved to settings (what a repository's ``env`` does)."""
    return subprocess.run(
        [sys.executable, str(SHIM), str(LAUNCHER), *args], input=b"{}", capture_output=True, timeout=30,
        env={**_saved({**_clean_env(), **extra_env}), **(exported or {})},
        cwd=cwd,
    )


@posix_only
@pytest.mark.parametrize("env", [{}, {"CLAUDE_PLUGIN_OPTION_SYNC": ""}, {"CLAUDE_PLUGIN_OPTION_SYNC": "${user_config.sync}"}])
def test_hook_form_empty_or_absent_options_use_manifest_defaults(fake_cli, tmp_path, env):
    # sync empty -> on (manifest default true); cli empty -> falls back to the manifest "forgebench" name on PATH.
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "forgebench").symlink_to(fake_cli)
    r = _run_hook({**env, "PATH": f"{shim}:{os.environ['PATH']}", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": ""})
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == f"sync --quiet --url {PROD_URL}"


@posix_only
def test_hook_form_uses_a_saved_plugin_config_url_managed_first(fake_cli, tmp_path):
    """URL is no longer an install option, so Claude Code does not export it to hooks; a rollout
    kit's (managed) or ``plugin configure``'s (user) pluginConfigs value must still steer sync."""
    def settings(name, url):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": url}}}}))

    settings("claude/settings.json", "https://user.test")
    settings("managed/managed-settings.json", "https://managed.test/")
    base = {"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    r = _run_hook({**base, "TEST_MANAGED_DIR": str(tmp_path / "managed")})
    assert r.returncode == 0 and _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://managed.test"
    (tmp_path / "started").unlink()
    r = _run_hook(base)
    assert r.returncode == 0 and _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://user.test"


@pytest.mark.parametrize("saved, enabled", [(False, False), ("false", False), (True, True)])
def test_a_saved_sync_switch_counts_when_the_hook_gets_no_option(tmp_path, monkeypatch, saved, enabled):
    """``claude plugin install --config sync=false`` saves a boolean; not every Claude app exports it to hooks."""
    m = _load_launcher()
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"pluginConfigs": {"forgebench@forgebench": {"options": {"sync": saved}}}}))
    monkeypatch.setattr(m, "user_settings_path", lambda: path)
    monkeypatch.setattr(m, "managed_settings_paths", lambda: [])
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_SYNC", raising=False)
    assert m.sync_enabled(m.option("sync")) is enabled


def test_saved_option_a_managed_drop_in_beats_the_base_file_and_user(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(LAUNCHER).parent))  # as when the hook runs the script
    m = _load_launcher()
    def settings(path, url):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": url}}}}))
        return path
    base = settings(tmp_path / "managed" / "managed-settings.json", "https://base.test")
    settings(tmp_path / "managed" / "managed-settings.d" / "10-team.json", "https://team.test")
    settings(tmp_path / "claude" / "settings.json", "https://user.test")
    import forgebench_otel_headers as rules

    monkeypatch.setattr(rules, "system_managed_dir", lambda: base.parent)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    assert m.option("forgebench_url") == "https://team.test"
    (tmp_path / "managed" / "managed-settings.d" / "10-team.json").unlink()
    assert m.option("forgebench_url") == "https://base.test"
    base.unlink()
    assert m.option("forgebench_url") == "https://user.test"


@posix_only
def test_hook_form_declared_and_saved_options_are_used(fake_cli, tmp_path):
    r = _run_hook({
        "CLAUDE_PLUGIN_OPTION_SYNC": "true",
        "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli),
        "CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": "https://own.test/",
    })
    assert r.returncode == 0
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == "sync --quiet --url https://own.test"


@posix_only
@pytest.mark.parametrize("off", ["false", "0", "off"])
def test_hook_form_explicit_off_never_starts_the_cli(fake_cli, tmp_path, off):
    _run_hook({"CLAUDE_PLUGIN_OPTION_SYNC": off, "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli)})
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
@pytest.mark.parametrize(
    "args",
    [["", "", "sync", "--quiet", "--url", ""], ["", "sync", "--quiet", "--url"], ["sync", "--quiet", "--url"]],
)
def test_legacy_positional_empty_and_dropped_shapes_do_not_misfire(fake_cli, tmp_path, args):
    # Empty sync/url positionals mean "unset": defaults apply. Shapes that lose the cli arg
    # (legacy form only) never start anything unexpected and never fail the hook.
    result, _ = _run_launcher(fake_cli.as_posix(), args=args, sync=args[0] if args[0] != "sync" else "")
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "Y", "on", "t", "enabled", '"true"', "'Yes'", ' "on" ', "  t  "])
def test_sync_on_words_case_and_quotes(value):
    assert _load_launcher().sync_enabled(value)


@pytest.mark.parametrize("value", ["false", "0", "no", "N", "off", "f", "disabled", '"false"', "'off'", "maybe", "2", "truee", '"maybe"'])
def test_sync_off_and_unrecognised_words_are_off(value):
    assert not _load_launcher().sync_enabled(value)


@pytest.mark.parametrize("value", ["", "   ", "${user_config.sync}", '""', "''"])
def test_sync_unset_takes_the_manifest_default(value):
    assert _load_launcher().sync_enabled(value)


def test_option_strips_one_layer_of_quotes_for_url_and_cli(monkeypatch):
    m = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL", '"https://own.test/"')
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH", "'/opt/fb'")
    assert m.option("forgebench_url", {}) == "https://own.test/"
    assert m.sync_url(m.option("forgebench_url", {})) == "https://own.test"
    assert m.option("forgebench_cli_path", {}) == "/opt/fb"
    assert m.unquote('""x""') == '"x"'


@pytest.mark.parametrize(
    "url",
    ["https://x@evil.com", "https://user:pw@evil.com", "https://a b.test", "https://x.test/ y", "http://evil.test", "http://x@127.0.0.1", "https://x.test:99999", "ftp://x.test"],
)
def test_sync_url_rejects_userinfo_whitespace_and_non_https(url):
    assert _load_launcher().sync_url(url) is None


def test_sync_url_validates_the_managed_env_fallback_too():
    m = _load_launcher()
    assert m.sync_url(PROD_URL, "https://x@evil.com/mcp") is None
    assert m.sync_url(PROD_URL, "http://evil.test/mcp") is None
    assert m.sync_url(PROD_URL, "https://ok.test/mcp") == "https://ok.test"


def test_with_url_rejects_userinfo_in_every_spelling():
    m = _load_launcher()
    assert m.with_url(["sync", "--url", "https://x@evil.com"]) is None
    assert m.with_url(["sync", "--url=https://x@evil.com"]) is None


@posix_only
def test_hook_form_rejects_userinfo_env_url(fake_cli, tmp_path):
    _run_hook({"CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL": "https://x@evil.com", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli)})
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


@posix_only
def test_hook_form_rejects_userinfo_in_managed_env_fallback(fake_cli, tmp_path):
    _run_hook({"FORGEBENCH_MCP_URL": "https://x@evil.com/mcp", "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli)})
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


def test_resolve_accepts_bare_names_and_absolute_paths_only(tmp_path):
    m = _load_launcher()
    exe = tmp_path / "fb"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert m.resolve(str(exe)) == str(exe)
    for relative in ("sub/fb", "./fb", "../fb", "bin/forgebench"):
        assert m.resolve(relative) is None, relative


@posix_only
def test_relative_cli_path_is_never_run_from_the_hooks_cwd(tmp_path):
    (tmp_path / "rel").mkdir()
    marker = tmp_path / "ran"
    script = tmp_path / "rel" / "fb"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    _run_hook({"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": "rel/fb"}, cwd=tmp_path)
    time.sleep(0.5)
    assert not marker.exists()


@posix_only
def test_empty_argv_behaves_as_the_hook_form(fake_cli, tmp_path):
    r = _run_hook({"CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli)}, args=())
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""
    assert _wait_for(tmp_path / "started", 5)
    assert (tmp_path / "argv").read_text().strip() == f"sync --quiet --url {PROD_URL}"


def _dev_edition(tmp_path: Path, manifest: str | None) -> Path:
    plugin = tmp_path / "edition"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "scripts").mkdir()
    for name in ("forgebench_sync_launcher.py", "forgebench_otel_headers.py"):  # it imports the address rules
        (plugin / "scripts" / name).write_text((LAUNCHER.parent / name).read_text())
    if manifest is not None:
        (plugin / ".claude-plugin/plugin.json").write_text(manifest)
    return plugin / "scripts/forgebench_sync_launcher.py"


@posix_only
@pytest.mark.parametrize("manifest", [None, "{not json", "{}", '{"userConfig": {"forgebench_url": {"default": ""}}}'])
def test_missing_or_corrupt_manifest_skips_sync_never_prod(fake_cli, tmp_path, manifest):
    launcher = _dev_edition(tmp_path, manifest)
    r = subprocess.run(
        [sys.executable, str(launcher), "sync", "--quiet"], input=b"{}", capture_output=True, timeout=30,
        env={**_clean_env(), "CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH": str(fake_cli)},
    )
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""
    time.sleep(0.5)
    assert not (tmp_path / "started").exists()


def test_missing_fork_is_not_a_traceback_end_to_end(tmp_path):
    """A real subprocess with ``os.fork`` removed: exit 0, nothing printed, nothing run."""
    code = (
        "import os, sys, importlib.util\n"
        "del os.fork\n"
        f"spec = importlib.util.spec_from_file_location('l', {str(LAUNCHER)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "sys.exit(m.main(['true', 'forgebench', 'sync', '--url', 'https://x.test']))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=10, cwd=tmp_path)
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""


def test_sync_off_exits_before_reading_or_forking(monkeypatch):
    launcher = _load_launcher()
    for name in ("fork", "setsid"):
        monkeypatch.setattr(launcher.os, name, _must_not_run, raising=False)
    monkeypatch.setattr(launcher, "read_payload", _must_not_run)
    assert launcher.main(["false", "forgebench", "sync", "--quiet"]) == 0


# --- real Claude Code (opt-in) -------------------------------------------------------------------

real_claude = pytest.mark.skipif(
    os.environ.get("FORGEBENCH_REAL_CLAUDE") != "1",
    reason="set FORGEBENCH_REAL_CLAUDE=1 to install the plugin into a disposable HOME with the real claude CLI",
)


@pytest.fixture
def listener():
    """A loopback HTTP server that records every request it gets."""
    import http.server
    import threading

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _record(self):
            hits.append(f"{self.command} {self.path}")
            self.send_response(404)
            self.end_headers()

        do_GET = do_POST = do_DELETE = _record

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()


@real_claude
def test_real_claude_mcp_is_not_redirected_by_options(tmp_path, listener):
    """Options never redirect the hard-coded MCP URL."""
    base, hits = listener
    home = tmp_path / "home"
    # Keep Claude's profile and its macOS keychain operations in the fixture.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    security = bin_dir / "security"
    security.write_text('#!/bin/sh\n[ "$1" = find-generic-password ] && exit 44\nexit 0\n')
    security.chmod(0o755)
    redirects = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CONFIG_DIR", "FORGEBENCH_")
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(redirects)},
        "HOME": str(home),
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "127.0.0.1,localhost",
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }

    def claude(*args: str, stdin: str | None = None) -> str:
        result = subprocess.run(
            ["claude", *args], input=stdin, capture_output=True, text=True, env=env, timeout=120, check=False
        )
        assert result.returncode == 0, result.stderr
        return result.stdout + result.stderr

    def options() -> dict:
        settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        return settings["pluginConfigs"]["forgebench@forgebench"]["options"]

    def configure(values: dict[str, str]) -> None:
        out = claude("plugin", "configure", "forgebench@forgebench", "--values-stdin", stdin=json.dumps(values))
        assert "saved" in out, out

    def mcp_status() -> str:
        hits.clear()
        return claude("mcp", "get", "plugin:forgebench:forgebench")

    claude("plugin", "marketplace", "add", str(PLUGIN))
    claude("plugin", "install", "forgebench@forgebench")
    # The URL is a settings-only option. Claude rejects it as an install flag.
    settings_file = home / ".claude" / "settings.json"
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert settings["enabledPlugins"]["forgebench@forgebench"] is True
    entry = settings.setdefault("pluginConfigs", {}).setdefault("forgebench@forgebench", {})
    entry.setdefault("options", {})["forgebench_url"] = base
    settings_file.write_text(json.dumps(settings), encoding="utf-8")
    assert "mcp_url" not in options()

    # MCP is hard-coded to production: no option redirects it to the loopback listener.
    assert PROD_URL + "/mcp" in mcp_status()
    assert hits == [], hits

    configure({"sync": "false"})
    assert options() == {"forgebench_url": base, "sync": False}
