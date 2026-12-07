"""Per-turn AI execution telemetry collector & persistence ledger.

Captures exact latency breakdown (DB pre/post, Manager LLM, Tools, RAG/Vector,
Final Reply), token usage (input/output/cost), model attribution, and human/AI
agent ownership without blocking async WebSocket or HTTP event loops.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import datetime
import threading
import uuid
from typing import Any, Optional

from app.core.tracing import trace_id_var
from app.db.tenancy import DEFAULT_TENANT_ID, current_tenant
from app.logger import logger
from app.services.metrics import record_llm_tokens
from app.services.telemetry import _estimate_cost as _configured_estimate_cost

_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "gpt-oss-120b": (0.15, 0.60),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "gpt-5.4-mini": (0.30, 1.20),
    "nvidia/nemotron-3.5-super-vl:free": (0.0, 0.0),
}


def estimate_cost_usd(model: Optional[str], tokens_in: int, tokens_out: int) -> float:
    """Estimate USD inference cost using `llm_pricing_json` first, then built-in rates."""
    m = (model or "").strip()
    tin = max(0, int(tokens_in or 0))
    tout = max(0, int(tokens_out or 0))
    configured = _configured_estimate_cost(m, tin, tout)
    if configured is not None:
        return round(float(configured), 6)
    in_rate, out_rate = _MODEL_PRICING_PER_1M.get(m, (0.20, 0.60))
    return round(((tin * in_rate) + (tout * out_rate)) / 1_000_000.0, 6)


@dataclass
class TurnTelemetryCollector:
    """Thread/async-safe per-turn accumulator attached via ContextVar during an AI turn."""

    tenant_id: str
    session_id: str
    channel: str = "web"
    actor_type: str = "ai_turn"
    agent_username: str | None = None
    phase1_db_ms: float = 0.0
    manager_ms: float = 0.0
    tools_ms: float = 0.0
    rag_ms: float = 0.0
    final_reply_ms: float = 0.0
    phase3_db_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str | None = None
    provider: str | None = None
    tool_calls_count: int = 0
    tool_names: list[str] = field(default_factory=list)
    cache_hit: bool = False
    outcome: str = "ok"
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add_usage(self, tokens_in: int, tokens_out: int, model: str | None = None) -> None:
        tin = max(0, int(tokens_in or 0))
        tout = max(0, int(tokens_out or 0))
        with self._lock:
            self.tokens_in += tin
            self.tokens_out += tout
            if model:
                m_clean = str(model).strip()[:100]
                self.model = m_clean
                low = m_clean.lower()
                if "openrouter/" in low or ":free" in low:
                    self.provider = "openrouter"
                elif low.startswith(("gpt-4", "gpt-5", "o1", "o3")):
                    self.provider = "openai"
                else:
                    self.provider = "groq"

    def add_manager_ms(self, ms: float) -> None:
        with self._lock:
            self.manager_ms += max(0.0, float(ms))

    def add_rag_ms(self, ms: float) -> None:
        with self._lock:
            self.rag_ms += max(0.0, float(ms))

    def add_tools_ms(self, ms: float, tool_names: list[str] | None = None) -> None:
        with self._lock:
            self.tools_ms += max(0.0, float(ms))
            if tool_names:
                self.tool_calls_count += len(tool_names)
                for n in tool_names:
                    clean_n = str(n)[:64]
                    if clean_n and clean_n not in self.tool_names:
                        self.tool_names.append(clean_n)

    def add_final_reply_ms(self, ms: float) -> None:
        with self._lock:
            self.final_reply_ms += max(0.0, float(ms))


active_turn_collector: ContextVar[TurnTelemetryCollector | None] = ContextVar(
    "active_turn_collector", default=None
)


def infer_provider(model: str | None, *, cache_hit: bool = False) -> str | None:
    if cache_hit:
        return "semantic_cache"
    m = (model or "").strip().lower()
    if not m:
        return None
    if "openrouter/" in m or ":free" in m:
        return "openrouter"
    if m.startswith(("gpt-4", "gpt-5", "o1", "o3")):
        return "openai"
    return "groq"


def record_turn_tokens(
    tenant_id: Optional[str],
    session_id: str,
    tokens_in: int,
    tokens_out: int,
    model: Optional[str] = None,
) -> None:
    """Update metrics, active turn collector, and UsageLog without raising on DB errors."""
    tin = max(0, int(tokens_in or 0))
    tout = max(0, int(tokens_out or 0))
    if tin + tout <= 0:
        return
    record_llm_tokens(tin, tout)
    try:
        collector = active_turn_collector.get()
        if collector is not None:
            collector.add_usage(tin, tout, model)
    except Exception as exc:
        logger.debug("Active turn collector usage update skipped: %s", exc)
    tid = (tenant_id or current_tenant.get() or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
    prev_tenant = current_tenant.get()
    try:
        from app.db.models import Tenant, UsageLog
        from app.db.session import SessionLocal
        from app.db.tenancy import bind_session

        with SessionLocal() as db:
            if not db.query(Tenant).execution_options(skip_tenant_filter=True).filter(Tenant.id == tid).first():
                return
            bind_session(db, tid)
            db.add(
                UsageLog(
                    tenant_id=tid,
                    session_id=(session_id or "system")[:64],
                    tokens_in=tin,
                    tokens_out=tout,
                    model=(model or "")[:100] or None,
                )
            )
            db.commit()
    except Exception as exc:
        logger.debug("Skipping usage_logs persistence: %s", exc)
    finally:
        current_tenant.set(prev_tenant)


def persist_turn_trace_sync(
    collector: TurnTelemetryCollector,
    *,
    total_ms: float | None = None,
    agent_username: str | None = None,
    outcome: str | None = None,
    channel: str | None = None,
    trace_id: str | None = None,
) -> str | None:
    """Persist one completed AI/Copilot turn trace into `ai_turn_traces`."""
    tid = (collector.tenant_id or current_tenant.get() or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
    sid = (collector.session_id or "system")[:64]
    model_val = (collector.model or "")[:100] or None
    tin = max(0, int(collector.tokens_in))
    tout = max(0, int(collector.tokens_out))
    tot_tok = tin + tout
    cost = estimate_cost_usd(model_val, tin, tout)
    stage_sum = (
        collector.phase1_db_ms
        + collector.manager_ms
        + collector.tools_ms
        + collector.rag_ms
        + collector.final_reply_ms
        + collector.phase3_db_ms
    )
    computed_total = round(max(0.0, float(total_ms if total_ms is not None else stage_sum)), 2)
    final_agent = (
        (agent_username if agent_username is not None else collector.agent_username)
        or ("ai:omnichannel" if collector.actor_type == "omnichannel_ai" else "ai:autonomous")
    )[:120]
    final_outcome = (outcome or collector.outcome or "ok")[:32]
    final_channel = (channel or collector.channel or "web")[:32]
    prov = collector.provider or infer_provider(model_val, cache_hit=collector.cache_hit)
    trace_val = (trace_id or trace_id_var.get() or "")[:64] or None

    prev_tenant = current_tenant.get()
    try:
        from app.db.models import AiTurnTrace, Tenant
        from app.db.session import SessionLocal
        from app.db.tenancy import bind_session

        row_id = str(uuid.uuid4())
        with SessionLocal() as db:
            if not db.query(Tenant).execution_options(skip_tenant_filter=True).filter(Tenant.id == tid).first():
                return None
            bind_session(db, tid)
            row = AiTurnTrace(
                id=row_id,
                tenant_id=tid,
                session_id=sid,
                channel=final_channel,
                actor_type=(collector.actor_type or "ai_turn")[:24],
                agent_username=final_agent,
                model=model_val,
                provider=prov[:32] if prov else None,
                tokens_in=tin,
                tokens_out=tout,
                total_tokens=tot_tok,
                cost_usd=float(cost),
                phase1_db_ms=round(max(0.0, collector.phase1_db_ms), 2),
                manager_ms=round(max(0.0, collector.manager_ms), 2),
                tools_ms=round(max(0.0, collector.tools_ms), 2),
                rag_ms=round(max(0.0, collector.rag_ms), 2),
                final_reply_ms=round(max(0.0, collector.final_reply_ms), 2),
                phase3_db_ms=round(max(0.0, collector.phase3_db_ms), 2),
                total_ms=computed_total,
                tool_calls_count=max(0, int(collector.tool_calls_count)),
                tool_names_json=list(collector.tool_names[:20]),
                cache_hit=bool(collector.cache_hit),
                outcome=final_outcome,
                trace_id=trace_val,
                created_at=datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
            )
            db.add(row)
            db.commit()
            return row_id
    except Exception as exc:
        logger.debug("Skipping AI turn trace persistence: %s", exc)
        return None
    finally:
        current_tenant.set(prev_tenant)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(float(ordered[idx]), 2)


def _display_agent_identity(
    username: str | None,
    actor_type: str,
    agent_map: dict[tuple[str, str], dict[str, str]],
    tenant_id: str,
) -> tuple[str, str, str]:
    uname = (username or "").strip() or (
        "ai:omnichannel" if actor_type == "omnichannel_ai" else "ai:autonomous"
    )
    if uname == "ai:autonomous":
        return uname, "Wrennon Autonomous AI", "AI Bot"
    if uname == "ai:omnichannel":
        return uname, "Wrennon Omnichannel AI", "AI Responder"
    meta = agent_map.get((tenant_id, uname))
    if meta:
        return uname, meta["full_name"] or uname, (meta["role"] or "agent").title()
    return uname, uname, "Agent"


def query_ai_telemetry_sync(
    *,
    tenant_id: str | None = None,
    agent_username: str | None = None,
    hours: int = 168,
    limit: int = 50,
    sort_by: str = "recent",
) -> dict[str, Any]:
    """Aggregate tenant-scoped AI tokens, USD cost, agent leaderboard & step latency."""
    from app.db.models import Agent, AiTurnTrace, Conversation, Tenant
    from app.db.session import SessionLocal
    from app.db.tenancy import bind_session

    cutoff = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(
        hours=max(1, min(hours, 24 * 90))
    )
    tid_scope = tenant_id or DEFAULT_TENANT_ID
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tid_scope)
            t_rows = (
                db.query(Tenant)
                .execution_options(skip_tenant_filter=True)
                .filter(Tenant.id == tid_scope)
                .all()
            )
            ag_rows = db.query(Agent).filter(Agent.tenant_id == tid_scope).all()
            trace_q = db.query(AiTurnTrace).filter(
                AiTurnTrace.tenant_id == tid_scope,
                AiTurnTrace.created_at >= cutoff,
            )
            if agent_username:
                trace_q = trace_q.filter(AiTurnTrace.agent_username == agent_username.strip())
            traces = trace_q.order_by(AiTurnTrace.created_at.desc()).limit(5000).all()
            conv_rows = (
                db.query(
                    Conversation.tenant_id,
                    Conversation.session_id,
                    Conversation.customer_email,
                    Conversation.subject,
                    Conversation.assigned_agent,
                    Conversation.resolved,
                )
                .filter(Conversation.tenant_id == tid_scope)
                .all()
            )
    finally:
        current_tenant.set(prev)

    tenant_map: dict[str, dict[str, Any]] = {
        t.id: {"id": t.id, "name": t.name, "slug": t.slug}
        for t in t_rows
    }
    agent_map: dict[tuple[str, str], dict[str, str]] = {
        (a.tenant_id, a.username): {"full_name": a.full_name or a.username, "role": a.role or "agent"}
        for a in ag_rows
    }
    conv_map: dict[tuple[str, str], dict[str, Any]] = {
        (c[0], c[1]): {
            "customer_email": c[2],
            "subject": c[3],
            "assigned_agent": c[4],
            "resolved": bool(c[5]),
        }
        for c in conv_rows
    }

    total_turns = len(traces)
    tot_in = sum(int(r.tokens_in or 0) for r in traces)
    tot_out = sum(int(r.tokens_out or 0) for r in traces)
    tot_tok = sum(int(r.total_tokens or 0) for r in traces)
    tot_cost = round(sum(float(r.cost_usd or 0.0) for r in traces), 6)
    cache_hits = sum(1 for r in traces if r.cache_hit)
    latencies = [float(r.total_ms or 0.0) for r in traces]
    avg_lat = round(sum(latencies) / total_turns, 2) if total_turns else 0.0

    def _avg_attr(attr: str) -> float:
        return round(sum(float(getattr(r, attr) or 0.0) for r in traces) / total_turns, 2) if total_turns else 0.0

    avg_breakdown = {
        "phase1_db_ms": _avg_attr("phase1_db_ms"),
        "manager_ms": _avg_attr("manager_ms"),
        "tools_ms": _avg_attr("tools_ms"),
        "rag_ms": _avg_attr("rag_ms"),
        "final_reply_ms": _avg_attr("final_reply_ms"),
        "phase3_db_ms": _avg_attr("phase3_db_ms"),
    }

    agent_buckets: dict[tuple[str, str], list[AiTurnTrace]] = {}
    model_buckets: dict[tuple[str, str], list[AiTurnTrace]] = {}
    conv_buckets: dict[tuple[str, str], list[AiTurnTrace]] = {}

    for r in traces:
        uname, _, _ = _display_agent_identity(r.agent_username, r.actor_type, agent_map, r.tenant_id)
        agent_buckets.setdefault((r.tenant_id, uname), []).append(r)
        m_key = (r.model or ("semantic-cache" if r.cache_hit else "default"), r.provider or "unknown")
        model_buckets.setdefault(m_key, []).append(r)
        conv_buckets.setdefault((r.tenant_id, r.session_id), []).append(r)

    agent_breakdown: list[dict[str, Any]] = []
    for (tid, uname), items in agent_buckets.items():
        n = len(items)
        _, disp_name, role_lbl = _display_agent_identity(uname, items[0].actor_type, agent_map, tid)
        t_meta = tenant_map.get(tid, {"name": tid, "slug": tid})
        a_in = sum(int(x.tokens_in or 0) for x in items)
        a_out = sum(int(x.tokens_out or 0) for x in items)
        a_tok = sum(int(x.total_tokens or 0) for x in items)
        a_cost = round(sum(float(x.cost_usd or 0.0) for x in items), 6)
        a_lats = [float(x.total_ms or 0.0) for x in items]
        model_counts: dict[str, int] = {}
        for x in items:
            mv = x.model or ("semantic-cache" if x.cache_hit else "default")
            model_counts[mv] = model_counts.get(mv, 0) + 1
        top_model = max(model_counts.items(), key=lambda kv: kv[1])[0] if model_counts else None
        agent_breakdown.append({
            "tenant_id": tid,
            "tenant_name": t_meta["name"],
            "tenant_slug": t_meta["slug"],
            "agent_username": uname,
            "agent_display_name": disp_name,
            "agent_role": role_lbl,
            "turns": n,
            "conversations_count": len({x.session_id for x in items}),
            "copilot_turns": sum(1 for x in items if x.actor_type == "copilot"),
            "ai_turns": sum(1 for x in items if x.actor_type == "ai_turn"),
            "omnichannel_turns": sum(1 for x in items if x.actor_type == "omnichannel_ai"),
            "tokens_in": a_in,
            "tokens_out": a_out,
            "total_tokens": a_tok,
            "avg_tokens_per_turn": round(a_tok / n, 1) if n else 0.0,
            "cost_usd": a_cost,
            "avg_latency_ms": round(sum(a_lats) / n, 2) if n else 0.0,
            "p95_latency_ms": _percentile(a_lats, 95),
            "avg_db_ms": round(sum(float(x.phase1_db_ms or 0.0) + float(x.phase3_db_ms or 0.0) for x in items) / n, 2),
            "avg_manager_ms": round(sum(float(x.manager_ms or 0.0) for x in items) / n, 2),
            "avg_tools_ms": round(sum(float(x.tools_ms or 0.0) for x in items) / n, 2),
            "avg_rag_ms": round(sum(float(x.rag_ms or 0.0) for x in items) / n, 2),
            "avg_final_reply_ms": round(sum(float(x.final_reply_ms or 0.0) for x in items) / n, 2),
            "cache_hits": sum(1 for x in items if x.cache_hit),
            "cache_hit_pct": round(100.0 * sum(1 for x in items if x.cache_hit) / n, 1),
            "handoff_count": sum(1 for x in items if x.outcome == "handoff"),
            "top_model": top_model,
        })
    agent_breakdown.sort(key=lambda row: (row["total_tokens"], row["turns"]), reverse=True)

    model_breakdown: list[dict[str, Any]] = []
    for (m_name, prov), items in model_buckets.items():
        n = len(items)
        model_breakdown.append({
            "model": m_name,
            "provider": prov,
            "turns": n,
            "tokens_in": sum(int(x.tokens_in or 0) for x in items),
            "tokens_out": sum(int(x.tokens_out or 0) for x in items),
            "total_tokens": sum(int(x.total_tokens or 0) for x in items),
            "cost_usd": round(sum(float(x.cost_usd or 0.0) for x in items), 6),
            "avg_latency_ms": round(sum(float(x.total_ms or 0.0) for x in items) / n, 2),
        })
    model_breakdown.sort(key=lambda row: (row["total_tokens"], row["turns"]), reverse=True)

    conversations: list[dict[str, Any]] = []
    for (tid, sid), items in conv_buckets.items():
        n = len(items)
        t_meta = tenant_map.get(tid, {"name": tid, "slug": tid})
        c_meta = conv_map.get((tid, sid), {})
        c_lats = [float(x.total_ms or 0.0) for x in items]
        last_dt = max((x.created_at for x in items if x.created_at), default=None)
        handlers = list(dict.fromkeys((x.agent_username or "ai:autonomous") for x in items))
        models = list(dict.fromkeys(x.model for x in items if x.model))
        conversations.append({
            "tenant_id": tid,
            "tenant_name": t_meta["name"],
            "session_id": sid,
            "channel": items[0].channel or "web",
            "agent_username": handlers[0] if handlers else "ai:autonomous",
            "handlers": handlers,
            "customer_email": c_meta.get("customer_email"),
            "subject": c_meta.get("subject"),
            "resolved": bool(c_meta.get("resolved")),
            "turns": n,
            "tokens_in": sum(int(x.tokens_in or 0) for x in items),
            "tokens_out": sum(int(x.tokens_out or 0) for x in items),
            "total_tokens": sum(int(x.total_tokens or 0) for x in items),
            "cost_usd": round(sum(float(x.cost_usd or 0.0) for x in items), 6),
            "avg_latency_ms": round(sum(c_lats) / n, 2),
            "max_latency_ms": round(max(c_lats), 2) if c_lats else 0.0,
            "avg_db_ms": round(sum(float(x.phase1_db_ms or 0.0) + float(x.phase3_db_ms or 0.0) for x in items) / n, 2),
            "avg_manager_ms": round(sum(float(x.manager_ms or 0.0) for x in items) / n, 2),
            "avg_tools_ms": round(sum(float(x.tools_ms or 0.0) for x in items) / n, 2),
            "avg_rag_ms": round(sum(float(x.rag_ms or 0.0) for x in items) / n, 2),
            "avg_final_reply_ms": round(sum(float(x.final_reply_ms or 0.0) for x in items) / n, 2),
            "models": models,
            "last_turn_at": last_dt.isoformat() if last_dt else None,
        })

    if sort_by == "tokens":
        conversations.sort(key=lambda r: (r["total_tokens"], r["turns"]), reverse=True)
    elif sort_by == "cost":
        conversations.sort(key=lambda r: (r["cost_usd"], r["total_tokens"]), reverse=True)
    elif sort_by == "latency":
        conversations.sort(key=lambda r: (r["avg_latency_ms"], r["max_latency_ms"]), reverse=True)
    else:
        conversations.sort(key=lambda r: r["last_turn_at"] or "", reverse=True)

    return {
        "window_hours": hours,
        "summary": {
            "total_turns": total_turns,
            "tokens_in": tot_in,
            "tokens_out": tot_out,
            "total_tokens": tot_tok,
            "total_cost_usd": tot_cost,
            "avg_cost_per_turn_usd": round(tot_cost / total_turns, 6) if total_turns else 0.0,
            "avg_latency_ms": avg_lat,
            "p95_latency_ms": _percentile(latencies, 95),
            "cache_hits": cache_hits,
            "cache_hit_rate_pct": round(100.0 * cache_hits / total_turns, 1) if total_turns else 0.0,
            "avg_breakdown_ms": avg_breakdown,
            "active_agents": len({row["agent_username"] for row in agent_breakdown}),
        },
        "agent_breakdown": agent_breakdown,
        "model_breakdown": model_breakdown,
        "conversations": conversations[:limit],
    }


def query_conversation_telemetry_sync(
    session_id: str,
    *,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Return full chronological turn-by-turn token, cost, and latency waterfall for one conversation."""
    from app.db.models import AiTurnTrace, UsageLog
    from app.db.session import SessionLocal
    from app.db.tenancy import bind_session

    tid_scope = tenant_id or DEFAULT_TENANT_ID
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tid_scope)
            traces = (
                db.query(AiTurnTrace)
                .filter(AiTurnTrace.tenant_id == tid_scope, AiTurnTrace.session_id == session_id)
                .order_by(AiTurnTrace.created_at.asc())
                .all()
            )
            legacy_logs = []
            if not traces:
                legacy_logs = (
                    db.query(UsageLog)
                    .filter(UsageLog.tenant_id == tid_scope, UsageLog.session_id == session_id)
                    .order_by(UsageLog.created_at.asc())
                    .all()
                )
    finally:
        current_tenant.set(prev)

    turns_out: list[dict[str, Any]] = []
    if traces:
        for t in traces:
            turns_out.append({
                "id": t.id,
                "tenant_id": t.tenant_id,
                "channel": t.channel,
                "actor_type": t.actor_type,
                "agent_username": t.agent_username,
                "model": t.model,
                "provider": t.provider,
                "tokens_in": int(t.tokens_in or 0),
                "tokens_out": int(t.tokens_out or 0),
                "total_tokens": int(t.total_tokens or 0),
                "cost_usd": round(float(t.cost_usd or 0.0), 6),
                "phase1_db_ms": round(float(t.phase1_db_ms or 0.0), 2),
                "manager_ms": round(float(t.manager_ms or 0.0), 2),
                "tools_ms": round(float(t.tools_ms or 0.0), 2),
                "rag_ms": round(float(t.rag_ms or 0.0), 2),
                "final_reply_ms": round(float(t.final_reply_ms or 0.0), 2),
                "phase3_db_ms": round(float(t.phase3_db_ms or 0.0), 2),
                "total_ms": round(float(t.total_ms or 0.0), 2),
                "tool_calls_count": int(t.tool_calls_count or 0),
                "tool_names": list(t.tool_names_json or []),
                "cache_hit": bool(t.cache_hit),
                "outcome": t.outcome,
                "trace_id": t.trace_id,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            })
    elif legacy_logs:
        for lg in legacy_logs:
            tin = int(lg.tokens_in or 0)
            tout = int(lg.tokens_out or 0)
            turns_out.append({
                "id": f"usage-{lg.id}",
                "tenant_id": lg.tenant_id,
                "channel": "web",
                "actor_type": "legacy_usage",
                "agent_username": "ai:autonomous",
                "model": lg.model,
                "provider": infer_provider(lg.model),
                "tokens_in": tin,
                "tokens_out": tout,
                "total_tokens": tin + tout,
                "cost_usd": estimate_cost_usd(lg.model, tin, tout),
                "phase1_db_ms": 0.0,
                "manager_ms": 0.0,
                "tools_ms": 0.0,
                "rag_ms": 0.0,
                "final_reply_ms": 0.0,
                "phase3_db_ms": 0.0,
                "total_ms": 0.0,
                "tool_calls_count": 0,
                "tool_names": [],
                "cache_hit": False,
                "outcome": "recorded",
                "trace_id": None,
                "created_at": lg.created_at.isoformat() if lg.created_at else None,
            })

    n = len(turns_out)
    lats = [float(x["total_ms"]) for x in turns_out if x["total_ms"] > 0]
    return {
        "session_id": session_id,
        "summary": {
            "total_turns": n,
            "tokens_in": sum(x["tokens_in"] for x in turns_out),
            "tokens_out": sum(x["tokens_out"] for x in turns_out),
            "total_tokens": sum(x["total_tokens"] for x in turns_out),
            "total_cost_usd": round(sum(x["cost_usd"] for x in turns_out), 6),
            "avg_latency_ms": round(sum(lats) / len(lats), 2) if lats else 0.0,
            "max_latency_ms": round(max(lats), 2) if lats else 0.0,
            "avg_breakdown_ms": {
                "phase1_db_ms": round(sum(x["phase1_db_ms"] for x in turns_out) / n, 2) if n else 0.0,
                "manager_ms": round(sum(x["manager_ms"] for x in turns_out) / n, 2) if n else 0.0,
                "tools_ms": round(sum(x["tools_ms"] for x in turns_out) / n, 2) if n else 0.0,
                "rag_ms": round(sum(x["rag_ms"] for x in turns_out) / n, 2) if n else 0.0,
                "final_reply_ms": round(sum(x["final_reply_ms"] for x in turns_out) / n, 2) if n else 0.0,
                "phase3_db_ms": round(sum(x["phase3_db_ms"] for x in turns_out) / n, 2) if n else 0.0,
            },
        },
        "turns": turns_out,
    }
