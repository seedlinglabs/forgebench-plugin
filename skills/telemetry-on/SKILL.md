---
name: telemetry-on
description: >-
  Turn on Claude Code telemetry and traces to forgebench: starts the browser sign-in and shows the link. Deterministic; run only when the user invokes it.
disable-model-invocation: true
allowed-tools: Bash(python3:*)
---

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" switch on 2>&1 || true`

The command above already ran; it is the whole action. Show its output to the user exactly as
printed, in a plain code block, with no summary before or after. Run nothing else.
