# Vendored: Langfuse Claude Code plugin hook

`langfuse_hook.py` is `hooks/langfuse_hook.py` from
[langfuse/claude-observability-plugin](https://github.com/langfuse/claude-observability-plugin)
at commit `b1619f994240ad49de4a97caa01d7d7853944fc0` (v1.2.2, 2026-10-26), MIT licence
(`LICENSE`, copied unchanged). Upstream file sha256:
`c6316bcef445b78e622d6f164c861074762fa479126e8f2751393c609bd192e9`; an exact copy is kept in
`tests/langfuse_parity/upstream/langfuse_hook.py.txt`. It parses the Claude Code transcript and assembles each turn
(generations with input history, thinking, usage; tools; subagents, async agents, teammates,
workflows; skills; levels; timestamps; per-session state across Stop firings) exactly as the
official plugin does. `scripts/forgebench_traces.py` runs it.

## Local changes (all marked `FORGEBENCH PATCH`)

| Where | Change | Why |
|---|---|---|
| module docstring | provenance line | |
| imports | remove unused `random` | the carrier ID is deterministic |
| `_forgebench_options`, `_opt`, `_core_opt` | read options from `forgebench_langfuse_otlp.OPTIONS`, never `os.environ` | no `LANGFUSE_*` / `CC_LANGFUSE_*` reads; ForgeBench sets the options |
| SDK import block | `Langfuse`, `propagate_attributes`, `otel_trace_api` from `forgebench_langfuse_otlp` | stdlib only: no Langfuse SDK, no OpenTelemetry |
| `LangfuseMedia` | always `None` | images are never captured (text markers only) |
| `create_langfuse_client` | no `LANGFUSE_MEDIA_UPLOAD_ENABLED` write | no SDK; never touch the environment |
| `_forgebench_phantom_span_id`, `_build_forced_trace_context`, `remote_parent` | phantom carrier span id from `sha256(trace id)` instead of `random.getrandbits(64)` | resends must be byte-identical |
| `load_hook_state`, `save_hook_state` | propagate state read and write errors (a missing state file still initializes an empty state) | only a successful parser commit clears a deferred SessionEnd |
| `read_new_jsonl`, `read_subagent_jsonl`, `build_session_history` | propagate the main transcript's stat and read errors, including the reads for consent and history | retries keep the final turn and reproduce the same spans |

Everything else is byte-for-byte upstream: `tests/test_langfuse_parity.py` diffs this file
against the stored upstream copy (hash checked) and fails on any changed hunk without a
`FORGEBENCH PATCH` marker, or if the number of hunks (19) changes. It also checks the output
against spans captured from the unmodified upstream hook on the real Langfuse SDK 4.18.0, and
that no `langfuse`/`opentelemetry` import or `random.getrandbits(64)` is left.

ForgeBench's own behaviour around the parser (consent watermark, history without turns from
before consent, emission keys in span ids, saving the parser state only after the batch is
stashed, a log without content) lives in `scripts/forgebench_traces.py` (`_wrap`), which
replaces module attributes the vendored code looks up at call time (`emit_turn`,
`build_session_history`, `build_turn_history_messages` while that runs, `EmissionCursor`,
`save_session_state`, `info`, `debug`); this file is not edited for it. `load_hook` refuses a
parser whose `STATE_DIR` fell back to upstream's `~/.claude/state`.

## Updating to a newer upstream commit

```sh
U=<clone of langfuse/claude-observability-plugin at the new commit>
cp "$U/hooks/langfuse_hook.py" scripts/_vendor/langfuse_claude_code/langfuse_hook.py
cp "$U/LICENSE" scripts/_vendor/langfuse_claude_code/LICENSE
cp "$U/hooks/langfuse_hook.py" tests/langfuse_parity/upstream/langfuse_hook.py.txt  # and update its sha256 here and in the test
# re-apply the patches above (search the old file for FORGEBENCH PATCH), update the commit here
# and in the docstring, re-capture tests/langfuse_parity/ with the FB-2166 capture harness
python3 -m pytest tests -q
```
If the new upstream needs an SDK call `forgebench_langfuse_otlp.py` does not provide, the parity
test fails: extend the stand-in to match the SDK's wire output, never the other way round.
