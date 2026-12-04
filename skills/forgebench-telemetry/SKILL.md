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

Capture is opt-in: run only what the user invoked. `enable` runs straight through
(the user typing it is the go-ahead) and shows what is sent as information;
`disable` and `traces off` undo it.

Helper: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/forgebench_otel.py" <command>`
(Python 3.10+, no forgebench CLI needed). It reads the plugin's
`forgebench_url` option; pass `--url` only if the user names another deployment.

- **status** (default when no argument): run `status` and relay its lines
  as they are. "Configured" is the local settings file; "Received" is the
  server's own report. Never call telemetry working from "Configured" alone.
- **enable** (usage and traces; invoking this command is the user's go-ahead, so do not ask):
  1. Run `plan` (with `--url <URL>` if the user named one, `--traces off` if they
     said usage only). Show the user its lines as information: where telemetry
     goes and what Claude Code will send. Do not ask a question.
  2. Go straight on to step 3 with the code it printed.
  3. Run `enable --confirm <code from plan>` (same `--url` / `--traces`) **in the background**
     (`run_in_background`), then read its output and give the user the sign-in
     link it prints. It waits up to 5 minutes for the browser.
  4. If the user's browser is on another machine (SSH, a container, a remote dev
     box) it ends on a "can't connect" page at `http://127.0.0.1:<port>/callback?...`.
     Ask them to paste that address, then run `finish-sign-in '<address>'`.
  5. When the background `enable` finishes, relay its result, and tell them to
     restart Claude Code, send one prompt, and ask for `status`.
  6. End with how to change it later: `/forgebench:forgebench-telemetry traces off`
     keeps usage only, `/forgebench:forgebench-telemetry disable` turns it off.
- **traces off**: run `traces off`. Usage reporting continues.
- **traces on**: run `plan`, show it, then `traces on --confirm <code>`.
- **disable**: run `disable`.

If the helper exits with "Not changed: …", relay that reason verbatim and do
not edit `settings.json` yourself to work around it (another exporter,
managed settings or a hand-edited Forgebench exporter are deliberate stops).
Never print the reporting key or the `OTEL_EXPORTER_OTLP_HEADERS` value.
