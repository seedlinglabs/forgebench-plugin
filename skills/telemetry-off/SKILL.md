---
name: telemetry-off
description: >-
  Turn off Claude Code telemetry to forgebench. Deterministic; run only when the user invokes it.
disable-model-invocation: true
allowed-tools: Bash(python3:*)
---

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" switch off 2>&1 || true`

The command above already ran; it is the whole action. Show its output to the user exactly as
printed, in a plain code block, with no summary before or after. Run nothing else.
