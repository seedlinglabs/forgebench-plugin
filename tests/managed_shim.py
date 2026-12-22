"""Run a plugin script the way a hook does, with Claude Code's system managed-settings directory
replaced by ``$TEST_MANAGED_DIR``: ``managed_shim.py <script> [args...]``.

The plugin takes no override for that directory (a repository's ``env`` could set one), so tests
inject it here, outside the plugin."""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

script = Path(sys.argv[1])
sys.argv = sys.argv[1:]
sys.path.insert(0, str(script.parent))
import forgebench_otel_headers as rules  # noqa: E402

managed = Path(os.environ.get("TEST_MANAGED_DIR") or "/nonexistent/forgebench-test")
rules.system_managed_dir = lambda: managed
if script.name == "forgebench_otel_headers.py":
    sys.exit(rules.main())
runpy.run_path(str(script), run_name="__main__")
