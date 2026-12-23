"""Parity with the official Langfuse Claude Code plugin (FB-2166).

``tests/langfuse_parity/`` holds 22 scenarios captured from the real upstream hook
(langfuse/claude-observability-plugin @ b1619f9) running on the real Langfuse Python SDK 4.18.0
with an in-memory exporter: ``golden/<scenario>.otlp.json`` is exactly what the SDK would have
POSTed. ``scripts/forgebench_traces.py`` runs the vendored hook on the same transcripts with
``forgebench_langfuse_otlp.py`` in place of the SDK; its spans must equal the golden spans in
everything except span ids (the goldens use a sequential id generator; ours are
deterministic hashes), compared through a span-id-independent canonical form.

Intended differences, asserted explicitly:
- no ``user.id`` (the server sets the user from the reporting key);
- resource: ``forgebench.source``, ``forgebench.device.id``, ``session.id`` added, and a stable
  ``service.instance.id`` (random per process in the SDK);
- scope: no ``public_key`` attribute (no Langfuse key on the client);
- no ``cwd``, ``project``, ``git_branch``, ``transcript_path`` (and the other
  ``traces.DROPPED_METADATA`` keys) metadata: less data leaves the machine, and the server drops
  them anyway;
- a generation's input history over 64,000 characters loses its oldest messages (with
  ``history_trimmed`` metadata); no captured scenario is that long, so none is trimmed;
- enums as integers (OTLP/JSON rule); the goldens were dumped with protobuf enum names.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PARITY = HERE / "langfuse_parity"
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import forgebench_traces as traces  # noqa: E402

MANIFEST = json.loads((PARITY / "manifest.json").read_text(encoding="utf-8"))
DEVICE = "device-parity"
ENUMS = {"SPAN_KIND_INTERNAL": 1, "STATUS_CODE_ERROR": 2}
ATTACHED_PARENT = "b7ad6b7169203331"


def run_scenario(name: str, workdir: Path, state: Path | None = None,
                 not_before: float | None = None) -> list[list[dict]]:
    """Run every firing of a scenario like capture.py did. Returns the encoded spans per firing.
    ``not_before``: a consent watermark, as every production firing passes one."""
    spec = MANIFEST[name]
    source = PARITY / spec["transcript"]
    stages = None
    if source.is_dir():  # staged: rows appended before each firing
        shutil.copytree(source, workdir / "w", ignore=shutil.ignore_patterns("stages"))
        stages = source / "stages"
        transcript = workdir / "w" / "transcript.jsonl"
        transcript.touch()
    else:
        shutil.copytree(source.parent, workdir / "w")
        transcript = workdir / "w" / source.name
    options = {k: v for k, v in spec["options"].items() if k != "LANGFUSE_USER_ID"}
    hook = traces.load_hook(options, state or workdir / "state")
    out = []
    for index, event in enumerate(spec["firings"], start=1):
        if stages is not None and (stages / f"{index}.jsonl").exists():
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write((stages / f"{index}.jsonl").read_text(encoding="utf-8"))
        out.append(traces.collect_spans(hook, spec["session_id"], transcript, event == "SessionEnd", not_before))
    return out


def _earliest_row(name: str) -> float:
    """The earliest row time anywhere in a scenario's files (stages and subagents included)."""
    source = PARITY / MANIFEST[name]["transcript"]
    folder = source if source.is_dir() else source.parent
    stamps = []
    for path in folder.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                when = json.loads(line).get("timestamp")
                stamps.append(datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp())
    assert stamps
    return min(stamps)


def _canonical(spans: list[dict]) -> list[dict]:
    """Spans with ids replaced by what they point at: a span is named by its content, a parent
    by the canonical name of the exported span it points to (or ``<not exported>``, or the
    external parent of attached mode)."""
    def own_key(span: dict) -> str:
        body = {k: v for k, v in span.items() if k not in ("spanId", "parentSpanId")}
        return json.dumps(body, sort_keys=True)

    by_id = {span["spanId"]: own_key(span) for span in spans}
    assert len(by_id) == len(spans), "span ids must be unique"
    out = []
    for span in spans:
        item = json.loads(own_key(span))
        parent = span.get("parentSpanId")
        if parent is None:
            item["parent"] = None
        elif parent in by_id:
            item["parent"] = by_id[parent]
        elif parent == ATTACHED_PARENT:
            item["parent"] = parent
        else:
            item["parent"] = "<not exported>"
        out.append(item)
    return sorted(out, key=lambda s: json.dumps(s, sort_keys=True))


def _golden(name: str) -> dict:
    return json.loads((PARITY / "golden" / f"{name}.otlp.json").read_text(encoding="utf-8"))


def _dropped_metadata(key: str) -> bool:
    """Metadata the plugin never sends (local paths, host, identity; the server drops the same)."""
    prefix = traces.METADATA_PREFIX
    return key.startswith(prefix) and key[len(prefix):] in traces.DROPPED_METADATA


def _golden_spans(doc: dict) -> list[dict]:
    spans = [span for rs in doc["resourceSpans"] for ss in rs["scopeSpans"] for span in ss["spans"]]
    for span in spans:
        span["kind"] = ENUMS[span["kind"]]
        if span.get("status", {}).get("code"):
            span["status"]["code"] = ENUMS[span["status"]["code"]]
        span["attributes"] = [a for a in span["attributes"] if a["key"] != "user.id"  # never sent
                              and not _dropped_metadata(a["key"])]
    return spans


@pytest.mark.parametrize("name", sorted(MANIFEST))
def test_spans_match_the_langfuse_plugin(name, tmp_path):
    firings = run_scenario(name, tmp_path)
    ours = [span for firing in firings for span in firing]
    golden = _golden_spans(_golden(name))
    assert len(ours) == len(golden)
    # Attributes compare as lists: the SDK's attribute order is kept too (not significant).
    assert _canonical(ours) == _canonical(golden)
    # Each span ships in the same hook firing as upstream's (held async turns, continuations).
    expected = MANIFEST[name]["span_names_per_firing"]
    got = {str(i): sorted(s["name"] for s in firing) for i, firing in enumerate(firings, start=1) if firing}
    assert got == expected


@pytest.mark.parametrize("name", sorted(MANIFEST))
def test_spans_match_the_langfuse_plugin_with_a_consent_watermark(name, tmp_path):
    """Production always passes a watermark (the consent wrapper runs): with one before every row,
    the spans still equal upstream's, ship in the same firings, and their bodies are
    byte-identical to the no-watermark path and across a fresh-state resend."""
    not_before = _earliest_row(name) - 1
    firings = run_scenario(name, tmp_path / "a", not_before=not_before)
    ours = [span for firing in firings for span in firing]
    golden = _golden_spans(_golden(name))
    assert len(ours) == len(golden)
    assert _canonical(ours) == _canonical(golden)
    got = {str(i): sorted(s["name"] for s in firing) for i, firing in enumerate(firings, start=1) if firing}
    assert got == MANIFEST[name]["span_names_per_firing"]
    resource = traces.resource_attributes(DEVICE, MANIFEST[name]["session_id"])
    again = [s for f in run_scenario(name, tmp_path / "b", not_before=not_before) for s in f]
    plain = [s for f in run_scenario(name, tmp_path / "c") for s in f]
    assert traces.batches(again, resource) == traces.batches(ours, resource) == traces.batches(plain, resource)


@pytest.mark.parametrize("name", sorted(MANIFEST))
def test_request_envelope_matches_with_forgebench_additions(name, tmp_path):
    spans = [s for firing in run_scenario(name, tmp_path) for s in firing]
    resource = traces.resource_attributes(DEVICE, MANIFEST[name]["session_id"])
    body = json.loads(traces.encode_body(spans, resource))
    golden = _golden(name)["resourceSpans"][0]
    ours = body["resourceSpans"][0]
    ours_resource = {a["key"]: a["value"] for a in ours["resource"]["attributes"]}
    golden_resource = {a["key"]: a["value"] for a in golden["resource"]["attributes"]}
    assert ours_resource.pop("forgebench.source") == {"stringValue": "claude-code-hook"}
    assert ours_resource.pop("forgebench.device.id") == {"stringValue": DEVICE}
    assert ours_resource.pop("session.id") == {"stringValue": MANIFEST[name]["session_id"]}
    instance = ours_resource.pop("service.instance.id")["stringValue"]
    assert len(instance) == 36 and golden_resource.pop("service.instance.id")
    assert ours_resource == golden_resource
    assert ours["scopeSpans"][0]["scope"] == {"name": golden["scopeSpans"][0]["scope"]["name"],
                                              "version": golden["scopeSpans"][0]["scope"]["version"]}
    assert len(body["resourceSpans"]) == 1 and len(ours["scopeSpans"]) == 1


def test_no_user_id_and_no_images_ever(tmp_path):
    spans = [s for f in run_scenario("simple_turn__user_id_and_tags", tmp_path / "a") for s in f]
    assert spans and all(a["key"] != "user.id" for s in spans for a in s["attributes"])
    tags = next(a for a in spans[0]["attributes"] if a["key"] == "langfuse.trace.tags")
    assert [v["stringValue"] for v in tags["value"]["arrayValue"]["values"]] == ["claude-code", "team-a", "ci"]
    image = json.dumps([s for f in run_scenario("image_turn", tmp_path / "b") for s in f])
    assert "[image image/png ~0KB]" in image and "iVBOR" not in image  # marker, never base64


def test_hook_never_reads_langfuse_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("LANGFUSE_USER_ID", "someone@example.com")
    monkeypatch.setenv("CC_LANGFUSE_TRACE_TAGS", "leak")
    monkeypatch.setenv("CC_LANGFUSE_CAPTURE_IMAGES", "true")
    monkeypatch.setenv("CC_LANGFUSE_TRACE_SEED", "env-seed")
    spans = [s for f in run_scenario("simple_turn", tmp_path) for s in f]
    golden = _golden_spans(_golden("simple_turn"))
    assert _canonical(spans) == _canonical(golden)


def test_vendored_hook_differs_from_upstream_only_in_marked_patches():
    vendored = (SCRIPTS / "_vendor" / "langfuse_claude_code" / "langfuse_hook.py").read_text(encoding="utf-8")
    assert "b1619f994240ad49de4a97caa01d7d7853944fc0" in vendored
    imports = [line.strip() for line in vendored.splitlines() if line.strip().startswith(("import ", "from "))]
    assert not [line for line in imports if line.split()[1].split(".")[0] in ("langfuse", "opentelemetry")]
    assert "random.getrandbits(64)\n" not in vendored and "getrandbits(64) or 1" not in vendored
    assert "os.environ.get(name)" not in vendored and "os.environ.get(key)" not in vendored


UPSTREAM_SHA256 = "c6316bcef445b78e622d6f164c861074762fa479126e8f2751393c609bd192e9"


def test_vendored_hook_is_upstream_plus_only_the_marked_patches():
    """``langfuse_parity/upstream/langfuse_hook.py.txt`` is upstream's file at the pinned commit
    (its sha256 is recorded in UPSTREAM.md). Every hunk where the vendored file differs from it
    carries a ``FORGEBENCH PATCH`` marker, and there are exactly as many hunks as UPSTREAM.md
    had when it was vendored (10): an unmarked edit anywhere fails here."""
    upstream_bytes = (PARITY / "upstream" / "langfuse_hook.py.txt").read_bytes()
    assert hashlib.sha256(upstream_bytes).hexdigest() == UPSTREAM_SHA256
    notes = (SCRIPTS / "_vendor" / "langfuse_claude_code" / "UPSTREAM.md").read_text(encoding="utf-8")
    assert UPSTREAM_SHA256 in notes
    upstream = upstream_bytes.decode("utf-8").splitlines()
    vendored = (SCRIPTS / "_vendor" / "langfuse_claude_code" / "langfuse_hook.py").read_text(encoding="utf-8").splitlines()
    hunks = [(i1, i2, j1, j2) for tag, i1, i2, j1, j2 in
             difflib.SequenceMatcher(None, upstream, vendored, autojunk=False).get_opcodes() if tag != "equal"]
    unmarked = [(i1 + 1, j1 + 1) for i1, i2, j1, j2 in hunks
                if not any("FORGEBENCH PATCH" in line for line in vendored[j1:j2])]
    assert unmarked == [], f"unmarked changes at (upstream line, vendored line): {unmarked}"
    assert len(hunks) == 10
