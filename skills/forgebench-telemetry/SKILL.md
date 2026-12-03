---
name: forgebench-telemetry
description: >-
  Turn Claude Code's OpenTelemetry export to forgebench on or off: usage
  (model requests, tokens, cost) and optional per-turn traces with prompts,
  model calls and tool calls, viewable in forgebench's Observability → Tracing.
  Run only when the user explicitly invokes it.
disable-model-invocation: true
argument-hint: "[status | enable | traces on | traces off | disable]"
---

# forgebench telemetry

Capture is opt-in. Do nothing the user did not ask for, and never run `enable`
or `traces on` without showing the plan first and getting a yes.

Helper: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" <command>`
(Python 3.10+, no forgebench CLI needed). It reads the plugin's
`forgebench_url` option; pass `--url` only if the user names another deployment.

- **status** (default when no argument): run `status` and relay its lines
  as they are. "Configured" is the local settings file; "Received" is the
  server's own report. Never call telemetry working from "Configured" alone.
- **enable** (traces on unless the user says usage only):
  1. Run `plan` (add `--traces off` for usage only). Show the user every
     line it prints: the keys it will write and what Claude Code will send.
     Check the "Telemetry goes to" URL with the user; if it is not their
     deployment, re-run `plan` with `--url <their URL>`.
  2. Ask the user to confirm. Stop if they do not.
  3. Run `enable --confirm <code from plan>` (same `--traces`). It opens the
     browser to sign in and choose a workspace; tell the user to finish there.
  4. Tell them to restart Claude Code, send one prompt, and ask for `status`.
- **traces off**: run `traces off`. Usage reporting continues.
- **traces on**: run `plan`, show it, confirm, then `traces on --confirm <code>`.
- **disable**: run `disable`.

If the helper exits with "Not changed: …", relay that reason verbatim and do
not edit `settings.json` yourself to work around it (another exporter,
managed settings or a hand-edited Forgebench exporter are deliberate stops).
Never print the reporting key or the `OTEL_EXPORTER_OTLP_HEADERS` value.
