# Langfuse plugin parity fixtures (FB-2166)

Provenance:

- `fixtures/upstream/`: the 9 transcript fixtures of langfuse/claude-observability-plugin
  (`tests/fixtures/transcripts/`) at `b1619f994240ad49de4a97caa01d7d7853944fc0`, MIT (`fixtures/upstream/LICENSE`).
- `fixtures/scenarios/`: 8 synthetic transcripts whose rows are copied from upstream's unit and
  integration tests (thinking, skills, images, fork, long content, staged continuation, staged
  async delivery, staged teammate). `stages/<n>.jsonl` is appended before hook firing `n`.
- `golden/<scenario>.otlp.json`: the OTLP `ExportTraceServiceRequest` the unmodified upstream hook
  produced through the real Langfuse Python SDK 4.18.0 (opentelemetry-sdk 1.46.2), with only the
  span exporter replaced by an in-memory one. Span ids come from a sequential id generator and
  `service.instance.id` is a placeholder; enums are protobuf names (OTLP/JSON on the wire uses integers).
- `manifest.json`: per scenario the transcript, session id, options (`CC_LANGFUSE_*`) and hook
  firings, plus which spans each firing exported.

Captured with the FB-2166 capture harness (`capture.py` / `make_scenarios.py`, kept with the ticket
notes, not in this repo). `tests/test_langfuse_parity.py` explains the comparison and the intended
differences (no `user.id`, ForgeBench resource attributes, no scope `public_key`).
