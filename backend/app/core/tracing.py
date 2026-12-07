"""Lightweight W3C Trace Context (`traceparent`), span timing, & OpenTelemetry bridge.

Provides distributed correlation IDs across HTTP requests, WebSockets, JSON logs,
background jobs, SQLAlchemy queries, Pinecone/Cohere calls, and outbound
ExternalStoreProvider requests. If OpenTelemetry SDK (`opentelemetry-api`) is
installed and configured, spans are mirrored to the active TracerProvider.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import re
import secrets
import time
from typing import Any, Optional

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="")
span_id_var: ContextVar[str] = ContextVar("span_id", default="")
parent_span_id_var: ContextVar[str] = ContextVar("parent_span_id", default="")

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")
_INSTRUMENTED_ENGINES: set[int] = set()
_SLOW_SQL_MS = 250.0

try:  # optional native OpenTelemetry integration
    from opentelemetry import trace as _otel_trace  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional extra package
    _otel_trace = None

_TELEMETRY_PROVIDER: Any = None


def init_telemetry(
    app: Any = None,
    *,
    endpoint: str | None = None,
    service_name: str | None = None,
    exporter: Any = None,
) -> bool:
    """Configure OpenTelemetry SDK TracerProvider + OTLP HTTP exporter when enabled."""
    global _TELEMETRY_PROVIDER
    if _otel_trace is None:
        return False

    from app.config import settings

    ep = (settings.otel_exporter_otlp_endpoint if endpoint is None else endpoint) or ""
    ep = ep.strip()
    if exporter is None and not ep:
        return False

    svc = (service_name or settings.otel_service_name or "wrennon").strip() or "wrennon"

    try:
        from opentelemetry.sdk.resources import Resource  # type: ignore[import-not-found]
        from opentelemetry.sdk.trace import TracerProvider  # type: ignore[import-not-found]
        from opentelemetry.sdk.trace.export import (  # type: ignore[import-not-found]
            BatchSpanProcessor,
            SimpleSpanProcessor,
        )
    except ImportError:  # pragma: no cover
        return False

    resource = Resource.create(
        {
            "service.name": svc,
            "deployment.environment": settings.app_env,
        }
    )
    provider = TracerProvider(resource=resource)

    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-not-found]
                OTLPSpanExporter,
            )
        except ImportError:  # pragma: no cover
            return False
        target = ep if ep.rstrip("/").endswith("/v1/traces") else f"{ep.rstrip('/')}/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=target)))

    _TELEMETRY_PROVIDER = provider
    try:
        if getattr(_otel_trace, "_TRACER_PROVIDER", None) is None:
            _otel_trace.set_tracer_provider(provider)
    except Exception as exc:
        from app.logger import logger
        logger.debug("OTel set_tracer_provider skipped: %s", exc)
    if app is not None and hasattr(app, "state"):
        app.state.telemetry_provider = provider
    return True


def shutdown_telemetry() -> None:
    """Flush and cleanly shut down the configured OpenTelemetry TracerProvider."""
    global _TELEMETRY_PROVIDER
    provider = _TELEMETRY_PROVIDER
    _TELEMETRY_PROVIDER = None
    if provider is not None:
        for fn_name, kwargs in (("force_flush", {"timeout_millis": 2000}), ("shutdown", {})):
            fn = getattr(provider, fn_name, None)
            if callable(fn):
                try:
                    fn(**kwargs)
                except Exception as exc:
                    from app.logger import logger
                    logger.debug("OTel %s failed: %s", fn_name, exc)


def _get_tracer() -> Any:
    if _TELEMETRY_PROVIDER is not None:
        return _TELEMETRY_PROVIDER.get_tracer("wrennon")
    if _otel_trace is not None:
        return _otel_trace.get_tracer("wrennon")
    return None


def parse_traceparent(raw: Optional[str]) -> tuple[str, str] | None:
    if not raw:
        return None
    m = _TRACEPARENT_RE.match(raw.strip().lower())
    if not m:
        return None
    _ver, tid, sid, _flags = m.groups()
    if tid == "0" * 32 or sid == "0" * 16:
        return None
    return tid, sid


def start_trace_context(
    traceparent: Optional[str] = None,
    request_id: Optional[str] = None,
) -> tuple[str, str, Any, Any]:
    """Bind a W3C trace_id + new span_id into ContextVars; return (trace_id, span_id, tok_t, tok_s)."""
    parsed = parse_traceparent(traceparent)
    if parsed:
        tid, _parent_span = parsed
    elif request_id and _REQ_ID_RE.match(request_id.strip()):
        cleaned = re.sub(r"[^0-9a-f]", "", request_id.strip().lower())
        tid = (cleaned + secrets.token_hex(16))[:32]
    else:
        tid = secrets.token_hex(16)
    sid = secrets.token_hex(8)
    tok_t = trace_id_var.set(tid)
    tok_s = span_id_var.set(sid)
    return tid, sid, tok_t, tok_s


def current_traceparent() -> Optional[str]:
    tid = trace_id_var.get()
    if not tid:
        return None
    sid = span_id_var.get() or secrets.token_hex(8)
    return f"00-{tid}-{sid}-01"


def outbound_trace_headers() -> dict[str, str]:
    """Return W3C `traceparent` + `X-Request-ID` headers for downstream HTTP calls."""
    tp = current_traceparent()
    if not tp:
        return {}
    return {
        "traceparent": tp,
        "X-Request-ID": trace_id_var.get(),
    }


def start_websocket_trace(websocket: Any) -> tuple[str, str, Any, Any]:
    """Extract traceparent/x-request-id from WS headers or query params and bind context."""
    headers = getattr(websocket, "headers", {}) or {}
    qparams = getattr(websocket, "query_params", {}) or {}
    tp = headers.get("traceparent") or qparams.get("traceparent")
    req_id = headers.get("x-request-id") or qparams.get("request_id")
    return start_trace_context(traceparent=tp, request_id=req_id)


@contextmanager
def trace_span(name: str, **attributes: Any) -> Generator[str, None, None]:
    """Run a block inside a child span linked to the active trace_id (plus OTel if installed)."""
    parent_sid = span_id_var.get()
    created_trace = False
    tok_t = None
    if not trace_id_var.get():
        tok_t = trace_id_var.set(secrets.token_hex(16))
        created_trace = True
    sid = secrets.token_hex(8)
    tok_p = parent_span_id_var.set(parent_sid)
    tok_s = span_id_var.set(sid)
    t0 = time.perf_counter()

    otel_cm = None
    tracer = _get_tracer()
    if tracer is not None:
        try:
            otel_cm = tracer.start_as_current_span(name)
            otel_span = otel_cm.__enter__()
            otel_span.set_attribute("wrennon.trace_id", trace_id_var.get())
            for k, v in attributes.items():
                if v is not None:
                    otel_span.set_attribute(k, str(v) if not isinstance(v, (bool, int, float, str)) else v)
        except Exception as exc:
            from app.logger import logger
            logger.debug("OTel start span failed for %s: %s", name, exc)
            otel_cm = None

    try:
        yield sid
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if otel_cm is not None:
            try:
                otel_cm.__exit__(None, None, None)
            except Exception as exc:
                from app.logger import logger
                logger.debug("OTel close span failed: %s", exc)
        try:
            from app.logger import logger
            logger.debug("span=%s trace_id=%s span_id=%s duration_ms=%.2f attrs=%s", name, trace_id_var.get(), sid, elapsed_ms, attributes)
        except Exception:  # nosec B110
            pass
        span_id_var.reset(tok_s)
        parent_span_id_var.reset(tok_p)
        if created_trace and tok_t is not None:
            trace_id_var.reset(tok_t)


@asynccontextmanager
async def async_trace_span(name: str, **attributes: Any) -> AsyncGenerator[str, None]:
    """Async context manager creating a child trace span across HTTP/WS/Worker/VectorStore."""
    with trace_span(name, **attributes) as sid:
        yield sid


def instrument_sqlalchemy_engines(*engines: Any) -> None:
    """Attach cursor timing & trace_id correlation hooks to SQLAlchemy engines."""
    from sqlalchemy import event

    for eng in engines:
        if eng is None:
            continue
        eid = id(eng)
        if eid in _INSTRUMENTED_ENGINES:
            continue
        _INSTRUMENTED_ENGINES.add(eid)

        @event.listens_for(eng, "before_cursor_execute")
        def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            context._wrennon_sql_start = time.perf_counter()

        @event.listens_for(eng, "after_cursor_execute")
        def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            t0 = getattr(context, "_wrennon_sql_start", None)
            if t0 is None:
                return
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            tid = trace_id_var.get()
            if elapsed_ms >= _SLOW_SQL_MS and tid:
                try:
                    from app.logger import logger
                    op = (statement or "").strip().split(None, 1)[0].upper() if statement else "SQL"
                    logger.warning("slow_sql op=%s duration_ms=%.1f trace_id=%s", op, elapsed_ms, tid)
                except Exception:  # nosec B110
                    pass


class TraceContextASGI:
    """Pure ASGI middleware extracting/injecting W3C traceparent across HTTP & WebSockets."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        hdrs = {k.lower(): v.decode("latin1", errors="replace") for k, v in scope.get("headers", [])}
        tid, sid, tok_t, tok_s = start_trace_context(
            traceparent=hdrs.get(b"traceparent"),
            request_id=hdrs.get(b"x-request-id"),
        )
        tp_out = f"00-{tid}-{sid}-01"
        method = scope.get("method", "WS")
        path = scope.get("path", "")
        t0 = time.perf_counter()
        status_holder = {"code": 200}

        async def send_with_trace(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = int(message.get("status") or 200)
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                if b"x-request-id" not in existing:
                    headers.append((b"x-request-id", tid.encode("ascii")))
                if b"traceparent" not in existing:
                    headers.append((b"traceparent", tp_out.encode("ascii")))
                if b"x-process-time-ms" not in existing:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    headers.append((b"x-process-time-ms", f"{elapsed_ms:.2f}".encode("ascii")))
                message["headers"] = headers
            await send(message)

        try:
            tracer = _get_tracer() if _TELEMETRY_PROVIDER is not None else None
            if tracer is not None:
                with tracer.start_as_current_span(f"{scope['type']}.{method}") as span:
                    span.set_attribute("wrennon.trace_id", tid)
                    span.set_attribute("url.path", path)
                    if scope["type"] == "http":
                        span.set_attribute("http.request.method", method)
                    await self.app(scope, receive, send_with_trace if scope["type"] == "http" else send)
            else:
                await self.app(scope, receive, send_with_trace if scope["type"] == "http" else send)
        finally:
            if scope["type"] == "http" and path not in ("/metrics", "/health", "/healthz"):
                try:
                    from app.services.metrics import record_http_request

                    route_obj = scope.get("route")
                    route_label = getattr(route_obj, "path", None)
                    if not isinstance(route_label, str):
                        route_label = path if path in ("/ready", "/readyz") else "_unmatched"
                    record_http_request(method, route_label, status_holder["code"], time.perf_counter() - t0)
                except Exception as exc:
                    from app.logger import logger
                    logger.debug("Metrics HTTP record skipped: %s", exc)
            span_id_var.reset(tok_s)
            trace_id_var.reset(tok_t)
