---
name: telemetry
description: >-
  Turn Claude Code telemetry and traces to forgebench on or off, show its status, or finish a
  sign-in from a browser on another machine. Traces: one per turn (prompt, each model call with
  its input history, reply, thinking and tokens, each tool call with input and output, subagents
  and skills), sent by the plugin's Stop/SessionEnd hook to forgebench; `off` stops them and the
  usage export. Deterministic: the plugin script does the work when the command is invoked. Run
  only when the user invokes it.
disable-model-invocation: true
allowed-tools: Bash(python3:*)
argument-hint: "on | off | status | finish <address>"
---

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" switch --data "${CLAUDE_PLUGIN_DATA}" '$ARGUMENTS' 2>&1 || true`

The command above already ran; it is the whole action. Show its output to the user exactly as
printed, in a plain code block, with no summary before or after. Run nothing else.
