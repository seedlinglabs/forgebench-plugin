"""Stdlib stand-in for the Langfuse SDK + OpenTelemetry API used by the vendored Langfuse hook.

The vendored hook (``_vendor/langfuse_claude_code/langfuse_hook.py``) builds every Claude Code
turn exactly as the official Langfuse plugin does. Upstream hands the result to the Langfuse
Python SDK (4.x) and its OpenTelemetry exporter. This module replaces that layer with the small
part of it the hook touches, and records finished spans instead of exporting them, so the
ForgeBench hook (``forgebench_traces.py``) can encode them as OTLP/JSON with the same span
names, parent links, times, status, flags and ``langfuse.*`` attributes, in the SDK's value
encoding (see the FB-2166 wire contract; tests/langfuse_parity/ holds the captured goldens).

Differences from the SDK, on purpose:
- span ids are deterministic (sha256 of the trace id, the parent's id, the observation's
  identity and its emission key, e.g. ``gen:<message id>`` or ``tool:<tool_use id>``), so running
  the hook twice on the same transcript gives byte-identical spans, and two observations that
  look alike still get different ids when different hook firings emit them. Local file paths
  never go into an id;
- no user id, no images (no ``LangfuseMedia``), no Langfuse keys, no network.

Python 3.10+, stdlib only.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import math
from typing import Any, Dict, Iterator, List, Optional

# Options the vendored hook reads through its patched ``_opt`` (CC_LANGFUSE_* names). Only
# ForgeBench sets them; the environment is never read. Images are never captured.
DEFAULT_OPTIONS: Dict[str, str] = {"CC_LANGFUSE_CAPTURE_IMAGES": "false"}
OPTIONS: Dict[str, str] = dict(DEFAULT_OPTIONS)

# What the SDK puts on the wire (resource, scope), pinned to the versions the goldens were
# captured with (langfuse 4.18.0, opentelemetry-sdk 1.46.2).
SDK_NAME = "langfuse-sdk"
SDK_VERSION = "4.18.0"
OTEL_SDK_VERSION = "1.46.2"

SPAN_KIND_INTERNAL = 1
STATUS_CODE_ERROR = 2
FLAG_HAS_IS_REMOTE = 0x100
FLAG_IS_REMOTE = 0x200

# Metadata keys that identify an observation within its parent (tool_use id, message index,
# workflow agent, turn number). Content and local paths never go into an id.
IDENTITY_METADATA = ("tool_id", "assistant_index", "workflow_agent_id", "workflow_run_id", "turn_number")

# The emission key (the vendored hook's EmissionCursor key) of the observation about to be
# created: set by the cursor when it allows an emission, taken by the next span that gets an id.
_emission_key: contextvars.ContextVar = contextvars.ContextVar("forgebench_emission_key", default=None)


def set_emission_key(key: Optional[str]) -> None:
    _emission_key.set(key)


def take_emission_key() -> Optional[str]:
    key = _emission_key.get()
    _emission_key.set(None)
    return key


def _hex_id(*parts: Any, bits: int) -> int:
    digest = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()
    value = int(digest[: bits // 4], 16)
    return value or 1


def phantom_span_id(trace_id_hex: Any) -> int:
    """The never-exported carrier parent of a turn root (upstream: ``random.getrandbits(64)``)."""
    return _hex_id("forgebench-phantom", str(trace_id_hex), bits=64)


# --------------------------------------------------------------------------- OTel API subset


class TraceFlags(int):
    SAMPLED = 0x01


class SpanContext:
    def __init__(self, trace_id: int, span_id: int, is_remote: bool = False,
                 trace_flags: int = 0, **_: Any) -> None:
        self.trace_id = int(trace_id)
        self.span_id = int(span_id)
        self.is_remote = bool(is_remote)
        self.trace_flags = int(trace_flags)


class NonRecordingSpan:
    def __init__(self, context: SpanContext) -> None:
        self._context = context

    def get_span_context(self) -> SpanContext:
        return self._context

    def is_recording(self) -> bool:
        return False


_current_span: contextvars.ContextVar = contextvars.ContextVar("forgebench_current_span", default=None)
_propagated: contextvars.ContextVar = contextvars.ContextVar("forgebench_propagated", default=None)


def set_span_in_context(span: Any) -> Dict[str, Any]:
    return {"span": span}


@contextlib.contextmanager
def use_span(span: Any, end_on_exit: bool = False) -> Iterator[Any]:
    token = _current_span.set(span)
    try:
        yield span
    finally:
        _current_span.reset(token)
        if end_on_exit:
            span.end()


class _OtelTraceApi:
    """``from opentelemetry import trace as otel_trace_api``: the names the hook uses."""

    TraceFlags = TraceFlags
    SpanContext = SpanContext
    NonRecordingSpan = NonRecordingSpan
    set_span_in_context = staticmethod(set_span_in_context)
    use_span = staticmethod(use_span)


otel_trace_api = _OtelTraceApi()


# --------------------------------------------------------------------------- value encoding


def _js_safe(value: int) -> bool:
    return -(2 ** 53) + 1 <= value <= 2 ** 53 - 1


def _prepare(obj: Any) -> Any:
    """The SDK EventSerializer's ``default`` pass, for the JSON-shaped values the hook emits."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, int):
        return obj if _js_safe(obj) else str(obj)
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "-Infinity" if obj < 0 else "Infinity"
        return obj
    if isinstance(obj, dict):
        return {_prepare(k): _prepare(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_prepare(v) for v in obj]
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return "<not serializable bytes>"
    return f"<{type(obj).__name__}>"


def serialize(obj: Any) -> Optional[str]:
    """The SDK's ``_serialize``: str as-is, anything else ``json.dumps`` (default separators,
    ``ensure_ascii=True``, insertion order)."""
    if obj is None or isinstance(obj, str):
        return obj
    try:
        return json.dumps(_prepare(obj))
    except Exception:  # noqa: BLE001 - mirrors the SDK's fallback
        return f'"<not serializable object of type: {type(obj).__name__}>"'


def _metadata_attributes(metadata: Any) -> Dict[str, Any]:
    prefix = "langfuse.observation.metadata"
    if not isinstance(metadata, dict):
        return {prefix: serialize(metadata)}
    return {f"{prefix}.{key}": (value if isinstance(value, (str, int)) else serialize(value))
            for key, value in metadata.items()}


def _observation_attributes(as_type: str, *, input: Any = None, output: Any = None,
                            metadata: Any = None, level: Any = None, status_message: Any = None,
                            version: Any = None, model: Any = None, usage_details: Any = None,
                            cost_details: Any = None, model_parameters: Any = None,
                            completion_start_time: Any = None, **_: Any) -> Dict[str, Any]:
    """``create_generation_attributes`` / ``create_span_attributes`` (same key order)."""
    attributes: Dict[str, Any] = {
        "langfuse.observation.type": as_type,
        "langfuse.observation.level": level,
        "langfuse.observation.status_message": status_message,
        "langfuse.version": version,
        "langfuse.observation.input": serialize(input),
        "langfuse.observation.output": serialize(output),
    }
    if as_type == "generation":
        attributes.update({
            "langfuse.observation.model.name": model,
            "langfuse.observation.usage_details": serialize(usage_details),
            "langfuse.observation.cost_details": serialize(cost_details),
            "langfuse.observation.completion_start_time": serialize(completion_start_time),
            "langfuse.observation.model.parameters": serialize(model_parameters),
        })
    if metadata is not None:
        attributes.update(_metadata_attributes(metadata))
    return {k: v for k, v in attributes.items() if v is not None}


# --------------------------------------------------------------------------- spans


class RecordedSpan:
    """An OTel SDK span, reduced to what the exporter would encode."""

    def __init__(self, tracer: "_Tracer", name: str, start_time: Optional[int],
                 trace_id: int, span_id: int, parent: Optional[SpanContext]) -> None:
        self._tracer = tracer
        self.name = name
        self.start_time = start_time
        self.end_time: Optional[int] = None
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent = parent
        self.attributes: Dict[str, Any] = {}
        self.status: Optional[Dict[str, Any]] = None
        self._ended = False

    # OTel Span API ---------------------------------------------------------------
    def get_span_context(self) -> SpanContext:
        return SpanContext(self.trace_id, self.span_id, is_remote=False, trace_flags=TraceFlags.SAMPLED)

    def is_recording(self) -> bool:
        return not self._ended

    def set_attribute(self, key: str, value: Any) -> None:
        if self._ended or value is None:
            return
        if isinstance(value, list):
            value = tuple(value)
        # BoundedAttributes: setting a key again moves it to the end.
        self.attributes.pop(key, None)
        self.attributes[key] = value

    def set_attributes(self, attributes: Dict[str, Any]) -> None:
        for key, value in attributes.items():
            self.set_attribute(key, value)

    def set_status(self, code: int, description: Optional[str] = None) -> None:
        if not self._ended:
            self.status = {"code": code, "message": description}

    def update_name(self, name: str) -> None:
        if not self._ended:
            self.name = name

    def end(self, end_time: Optional[int] = None) -> None:
        if self._ended:
            return
        self._ended = True
        self.end_time = end_time if end_time is not None else self.start_time
        self._tracer.finished.append(self)


class _Tracer:
    def __init__(self) -> None:
        self.finished: List[RecordedSpan] = []
        self.issued: set = set()
        self._provisional = 0

    def start_span(self, name: str, start_time: Optional[int] = None,
                   context: Optional[Dict[str, Any]] = None, **_: Any) -> RecordedSpan:
        parent_span = (context or {}).get("span") if context is not None else _current_span.get()
        parent_ctx = parent_span.get_span_context() if parent_span is not None else None
        propagated = _propagated.get() or {}
        if parent_ctx is not None:
            trace_id = parent_ctx.trace_id
        else:
            # Upstream: a random trace id (only for a turn whose user row has no uuid).
            trace_id = _hex_id("forgebench-trace", propagated.get("session.id"), name, start_time, bits=128)
        self._provisional += 1
        span = RecordedSpan(self, name, start_time, trace_id, self._provisional, parent_ctx)
        # LangfuseSpanProcessor.on_start: propagated trace attributes, then the app-root mark
        # for a span whose parent this process does not export.
        span.set_attributes(propagated)
        if not isinstance(parent_span, RecordedSpan):
            span.set_attribute("langfuse.internal.is_app_root", True)
        return span

    def assign_id(self, span: RecordedSpan, as_type: str, metadata: Any) -> None:
        identity = [metadata.get(k) for k in IDENTITY_METADATA] if isinstance(metadata, dict) else []
        parent_id = span.parent.span_id if span.parent is not None else None
        base = ["forgebench-span", format(span.trace_id, "032x"),
                format(parent_id, "016x") if parent_id is not None else None,
                span.name, as_type, span.start_time, identity, take_emission_key()]
        span_id = _hex_id(*base, bits=64)
        n = 1
        while span_id in self.issued:  # same identity twice in one run: keep them apart, stably
            n += 1
            span_id = _hex_id(*base, n, bits=64)
        self.issued.add(span_id)
        span.span_id = span_id


class Observation:
    """``LangfuseObservationWrapper``: the parts the hook uses."""

    def __init__(self, otel_span: RecordedSpan, as_type: str, **kwargs: Any) -> None:
        self._otel_span = otel_span
        self._as_type = as_type
        otel_span.set_attribute("langfuse.observation.type", as_type)
        self.trace_id = format(otel_span.trace_id, "032x")
        self.id = format(otel_span.span_id, "016x")
        attributes = _observation_attributes(as_type, **kwargs)
        attributes.pop("langfuse.observation.type", None)
        otel_span.set_attributes(attributes)
        self._error_status(kwargs.get("level"), kwargs.get("status_message"))

    def _error_status(self, level: Any, status_message: Any) -> None:
        if level == "ERROR":
            self._otel_span.set_status(STATUS_CODE_ERROR, status_message)

    def update(self, **kwargs: Any) -> "Observation":
        if not self._otel_span.is_recording():
            return self
        name = kwargs.pop("name", None)
        if name:
            self._otel_span.update_name(name)
        self._otel_span.set_attributes(_observation_attributes(self._as_type, **kwargs))
        self._error_status(kwargs.get("level"), kwargs.get("status_message"))
        return self

    def end(self, *, end_time: Optional[int] = None) -> "Observation":
        self._otel_span.end(end_time=end_time)
        return self


class Langfuse:
    """The ``Langfuse`` client surface the hook touches; records spans instead of exporting."""

    def __init__(self, **_: Any) -> None:
        self._otel_tracer = _Tracer()

    @staticmethod
    def create_trace_id(*, seed: Optional[str] = None) -> str:
        if seed is None:
            raise ValueError("ForgeBench trace ids are always seeded")
        return hashlib.sha256(seed.encode("utf-8")).digest()[:16].hex()

    def _create_observation_from_otel_span(self, *, otel_span: RecordedSpan, as_type: str,
                                           **kwargs: Any) -> Observation:
        self._otel_tracer.assign_id(otel_span, as_type, kwargs.get("metadata"))
        return Observation(otel_span, as_type, **kwargs)

    @property
    def finished_spans(self) -> List[RecordedSpan]:
        return list(self._otel_tracer.finished)

    def flush(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


@contextlib.contextmanager
def propagate_attributes(*, session_id: Optional[str] = None, user_id: Optional[str] = None,
                         trace_name: Optional[str] = None, tags: Optional[List[str]] = None,
                         **_: Any) -> Iterator[None]:
    """Trace-level attributes copied onto every span started inside. ``user_id`` is dropped on
    purpose: ForgeBench sets the user from the reporting key, never from the client."""
    values: Dict[str, Any] = {}
    if session_id is not None:
        values["session.id"] = session_id
    if tags:
        values["langfuse.trace.tags"] = tuple(tags)
    if trace_name is not None:
        values["langfuse.trace.name"] = trace_name
    token = _propagated.set({**(_propagated.get() or {}), **values})
    try:
        yield
    finally:
        _propagated.reset(token)


# --------------------------------------------------------------------------- OTLP/JSON


def any_value(value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (tuple, list)):
        return {"arrayValue": {"values": [any_value(v) for v in value]}}
    return {"stringValue": str(value)}


def key_values(attributes: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"key": k, "value": any_value(v)} for k, v in attributes.items()]


def encode_span(span: RecordedSpan) -> Dict[str, Any]:
    """One span in OTLP/JSON (ids hex, enums as integers, int64 as strings)."""
    out: Dict[str, Any] = {
        "traceId": format(span.trace_id, "032x"),
        "spanId": format(span.span_id, "016x"),
    }
    if span.parent is not None:
        out["parentSpanId"] = format(span.parent.span_id, "016x")
    out["name"] = span.name
    out["kind"] = SPAN_KIND_INTERNAL
    if span.start_time is not None:
        out["startTimeUnixNano"] = str(span.start_time)
    if span.end_time is not None:
        out["endTimeUnixNano"] = str(span.end_time)
    out["attributes"] = key_values(span.attributes)
    status: Dict[str, Any] = {}
    if span.status:
        if span.status.get("message") is not None:
            status["message"] = span.status["message"]
        status["code"] = span.status["code"]
    out["status"] = status
    out["flags"] = FLAG_HAS_IS_REMOTE | (FLAG_IS_REMOTE if span.parent is not None and span.parent.is_remote else 0)
    return out


def sdk_resource_attributes(instance_id: str) -> Dict[str, Any]:
    """The OTel SDK's default resource (``service.instance.id`` is random per process there;
    the caller passes a stable value so resends stay byte-identical)."""
    return {
        "telemetry.sdk.language": "python",
        "telemetry.sdk.name": "opentelemetry",
        "telemetry.sdk.version": OTEL_SDK_VERSION,
        "service.instance.id": instance_id,
        "service.name": "unknown_service:python",
    }


def encode_request(spans: List[Dict[str, Any]], resource: Dict[str, Any]) -> Dict[str, Any]:
    """An ``ExportTraceServiceRequest`` with one resource and the SDK's scope. The scope's
    ``public_key`` attribute is left out: there is no Langfuse key on the client."""
    return {"resourceSpans": [{
        "resource": {"attributes": key_values(resource)},
        "scopeSpans": [{"scope": {"name": SDK_NAME, "version": SDK_VERSION}, "spans": spans}],
    }]}
