"""Privacy-safe request and model usage telemetry."""

from __future__ import annotations

import asyncio
import contextvars
import json
import time

from app.config import settings
from app.logger import logger

request_id_context: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
llm_purpose_context: contextvars.ContextVar[str] = contextvars.ContextVar("llm_purpose", default="assistant")

_USAGE_QUEUE: asyncio.Queue | None = None
_USAGE_FLUSH_TASK: asyncio.Task | None = None


def _token_count(usage, name: str) -> int | None:
    value = getattr(usage, name, None) if usage is not None else None
    try:
        count = int(value)
        return count if count >= 0 else None
    except (TypeError, ValueError):
        return None


def _estimate_cost(model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    if prompt_tokens is None or completion_tokens is None:
        return None
    try:
        pricing = json.loads(settings.llm_pricing_json or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = rates.get("input_usd_per_1m")
        output_rate = rates.get("output_usd_per_1m")
        if input_rate is None or output_rate is None:
            return None
        return (prompt_tokens * float(input_rate) + completion_tokens * float(output_rate)) / 1_000_000
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _build_usage_record_and_metrics(
    *,
    provider: str,
    model: str,
    usage,
    started_at: float,
    error: Exception | None = None,
):
    prompt_tokens = _token_count(usage, "prompt_tokens")
    completion_tokens = _token_count(usage, "completion_tokens")
    total_tokens = _token_count(usage, "total_tokens")
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens

    from app.db.models import LLMUsageRecord
    from app.services.metrics import record_llm_call, record_llm_tokens
    from app.services.turn_telemetry import active_turn_collector

    record_llm_call(provider, "error" if error else "success")
    if not error and (prompt_tokens or completion_tokens):
        record_llm_tokens(prompt_tokens or 0, completion_tokens or 0)
        try:
            collector = active_turn_collector.get()
            if collector is not None:
                collector.add_usage(prompt_tokens or 0, completion_tokens or 0, model)
        except Exception as exc:
            logger.debug("Turn telemetry usage hook skipped: %s", exc)

    return LLMUsageRecord(
        request_id=request_id_context.get(),
        provider=provider[:32],
        model=(model or "unknown")[:120],
        purpose=llm_purpose_context.get()[:48],
        status="error" if error else "success",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        latency_ms=max(0, int((time.perf_counter() - started_at) * 1000)),
        estimated_cost_usd=_estimate_cost(model, prompt_tokens, completion_tokens),
        error_type=type(error).__name__[:80] if error else None,
    )


def _persist_batch_sync(records: list) -> None:
    if not records:
        return
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            db.add_all(records)
            db.commit()
    except Exception as exc:  # telemetry must never impact availability
        logger.warning("LLM usage telemetry batch persistence failed (%s)", type(exc).__name__)


async def _usage_flush_loop(queue: asyncio.Queue) -> None:
    while True:
        try:
            first = await queue.get()
            batch = [first]
            while len(batch) < 32 and not queue.empty():
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            await asyncio.to_thread(_persist_batch_sync, batch)
            for _ in batch:
                queue.task_done()
        except asyncio.CancelledError:
            # Drain remaining items cleanly before task exits
            remaining = []
            while not queue.empty():
                try:
                    remaining.append(queue.get_nowait())
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break
            if remaining:
                await asyncio.to_thread(_persist_batch_sync, remaining)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM usage flush worker error (%s)", type(exc).__name__)
            await asyncio.sleep(1)


def _ensure_usage_worker() -> asyncio.Queue | None:
    global _USAGE_QUEUE, _USAGE_FLUSH_TASK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _USAGE_QUEUE is None or getattr(_USAGE_QUEUE, "_bound_loop", None) is not loop:
        _USAGE_QUEUE = asyncio.Queue(maxsize=2048)
        _USAGE_QUEUE._bound_loop = loop  # type: ignore[attr-defined]
        _USAGE_FLUSH_TASK = None
    if _USAGE_FLUSH_TASK is None or _USAGE_FLUSH_TASK.done():
        _USAGE_FLUSH_TASK = loop.create_task(_usage_flush_loop(_USAGE_QUEUE))
    return _USAGE_QUEUE


def enqueue_llm_usage(
    *,
    provider: str,
    model: str,
    usage,
    started_at: float,
    error: Exception | None = None,
) -> None:
    """Record metrics immediately and buffer SQL telemetry writes off the request hot path."""
    record = _build_usage_record_and_metrics(
        provider=provider, model=model, usage=usage, started_at=started_at, error=error
    )
    q = _ensure_usage_worker()
    if q is not None:
        try:
            q.put_nowait(record)
            return
        except asyncio.QueueFull:
            logger.debug("LLM usage telemetry queue full; falling back to direct write")
    _persist_batch_sync([record])


async def flush_llm_usage_queue() -> None:
    """Drain queued LLM telemetry records during graceful shutdown."""
    global _USAGE_FLUSH_TASK
    if _USAGE_FLUSH_TASK and not _USAGE_FLUSH_TASK.done():
        _USAGE_FLUSH_TASK.cancel()
        try:
            await _USAGE_FLUSH_TASK
        except asyncio.CancelledError:
            pass
    _USAGE_FLUSH_TASK = None
    if _USAGE_QUEUE and not _USAGE_QUEUE.empty():
        remaining = []
        while not _USAGE_QUEUE.empty():
            try:
                remaining.append(_USAGE_QUEUE.get_nowait())
                _USAGE_QUEUE.task_done()
            except asyncio.QueueEmpty:
                break
        if remaining:
            await asyncio.to_thread(_persist_batch_sync, remaining)


def persist_llm_usage(
    *,
    provider: str,
    model: str,
    usage,
    started_at: float,
    error: Exception | None = None,
) -> None:
    """Store usage metadata synchronously (kept for direct callers and unit tests)."""
    record = _build_usage_record_and_metrics(
        provider=provider, model=model, usage=usage, started_at=started_at, error=error
    )
    _persist_batch_sync([record])
