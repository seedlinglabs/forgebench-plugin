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
- **enable** (usage and traces unless the user says usage only):
  1. Run `plan`. Show the user every line it prints: the keys it will write,
     where telemetry goes and what Claude Code will send.
  2. Ask one question that names both the destination and the content, e.g.
     "Send usage **and traces (your prompts, model calls, tool calls and their
     output)** to `<Telemetry goes to URL>`? Reply yes, usage only, or give your
     Forgebench URL." Stop if they decline.
     - Another URL: re-run `plan --url <it>` and ask again; pass the same `--url`
       to `enable`, which also saves it so session sync uses that deployment.
     - Usage only: re-run `plan --traces off` and ask again; pass `--traces off`.
  3. Run `enable --confirm <code from plan>` **in the background**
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
- **traces on**: run `plan`, show it, confirm, then `traces on --confirm <code>`.
- **disable**: run `disable`.

If the helper exits with "Not changed: …", relay that reason verbatim and do
not edit `settings.json` yourself to work around it (another exporter,
managed settings or a hand-edited Forgebench exporter are deliberate stops).
Never print the reporting key or the `OTEL_EXPORTER_OTLP_HEADERS` value.
