---
name: telemetry-finish
description: >-
  Finish a forgebench telemetry sign-in from a browser on another machine: pass the 'can't connect' address. Run only when the user invokes it.
disable-model-invocation: true
allowed-tools: Bash(python3:*)
argument-hint: "<the can't-connect address>"
---

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" switch finish '$ARGUMENTS' 2>&1 || true`

The command above already ran; it is the whole action. Show its output to the user exactly as
printed, in a plain code block, with no summary before or after. Run nothing else.
