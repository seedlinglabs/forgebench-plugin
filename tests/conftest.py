"""Every test runs with a scratch HOME and Forgebench state directory, so nothing (the trace
hook's log, parser state, outbox) is ever written to the real home directory. Tests that need
a specific layout (the ``home`` fixtures) set their own on top of this."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _no_claude_shell(monkeypatch):
    """Run from a coding agent's shell, the suite must answer as it does in CI."""
    monkeypatch.delenv("CLAUDECODE", raising=False)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    scratch = tmp_path_factory.mktemp("isolated-home")
    monkeypatch.setenv("HOME", str(scratch))
    monkeypatch.setenv("FORGEBENCH_STATE_DIR", str(scratch / ".forgebench-session-reviewer"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(scratch / ".claude"))
    traces = sys.modules.get("forgebench_traces")
    if traces is not None:
        monkeypatch.setattr(traces, "_log", None)  # a logger opened by an earlier test points elsewhere
    yield
    if traces is None and "forgebench_traces" in sys.modules:
        sys.modules["forgebench_traces"]._log = None
