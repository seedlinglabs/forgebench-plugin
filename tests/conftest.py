import pytest


@pytest.fixture(autouse=True)
def _no_claude_shell(monkeypatch):
    """Run from a coding agent's shell, the suite must answer as it does in CI."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
