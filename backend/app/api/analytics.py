import asyncio
from fastapi import APIRouter, Depends, Query
from app.services.analytics import get_stats
from app.auth.access import get_conversation_or_404, require_permission
from app.auth.dependencies import get_current_agent
from app.db.models import Agent
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta, timezone
from app.db.session import get_db

router = APIRouter()


@router.get("/llm-usage")
def llm_usage(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    agent: Agent = Depends(require_permission("view_analytics")),
):
    """Provider spend and reliability. Rates not configured for a model remain unknown."""
    from app.db.models import LLMUsageRecord

    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(
            LLMUsageRecord.provider,
            LLMUsageRecord.model,
            LLMUsageRecord.status,
            func.count(LLMUsageRecord.id),
            func.sum(LLMUsageRecord.prompt_tokens),
            func.sum(LLMUsageRecord.completion_tokens),
            func.sum(LLMUsageRecord.total_tokens),
            func.avg(LLMUsageRecord.latency_ms),
            func.sum(LLMUsageRecord.estimated_cost_usd),
            func.count(LLMUsageRecord.estimated_cost_usd),
        )
        .filter(LLMUsageRecord.created_at >= since)
        .group_by(LLMUsageRecord.provider, LLMUsageRecord.model, LLMUsageRecord.status)
        .all()
    )
    groups = [
        {
            "provider": row[0], "model": row[1], "status": row[2], "calls": int(row[3] or 0),
            "prompt_tokens": int(row[4] or 0), "completion_tokens": int(row[5] or 0),
            "total_tokens": int(row[6] or 0), "avg_latency_ms": round(float(row[7] or 0), 1),
            "estimated_cost_usd": round(float(row[8]), 8) if row[9] else None,
        }
        for row in rows
    ]
    return {
        "period_days": days,
        "calls": sum(g["calls"] for g in groups),
        "errors": sum(g["calls"] for g in groups if g["status"] == "error"),
        "estimated_cost_usd": round(sum(g["estimated_cost_usd"] or 0 for g in groups), 8)
        if any(g["estimated_cost_usd"] is not None for g in groups) else None,
        "groups": groups,
    }


@router.get("/background-jobs")
def background_job_health(
    db: Session = Depends(get_db),
    agent: Agent = Depends(require_permission("view_analytics")),
):
    """Queue depth and dead-letter count, without exposing job payloads."""
    from datetime import datetime, timezone
    from app.db.models import BackgroundJob

    grouped = db.query(BackgroundJob.status, func.count(BackgroundJob.id)).group_by(BackgroundJob.status).all()
    counts = {status: int(count) for status, count in grouped}
    oldest = db.query(func.min(BackgroundJob.created_at)).filter(BackgroundJob.status == "queued").scalar()
    age = None
    if oldest:
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=timezone.utc)
        age = max(0, int((datetime.now(timezone.utc) - oldest).total_seconds()))
    return {"counts_by_status": counts, "queued": counts.get("queued", 0), "dead": counts.get("dead", 0),
            "oldest_queued_age_seconds": age}

@router.get("/stats")
async def analytics_stats(agent: Agent = Depends(require_permission("view_analytics"))):
    """Returns outcome-based analytics and revenue tracking data."""
    return get_stats()

@router.get("/dashboard-metrics")
def get_dashboard_metrics(
    date_range: str = Query("all", alias="range", description="Date range: today, 7d, 30d, quarter, ytd, all"),
    db: Session = Depends(get_db),
    agent: Agent = Depends(require_permission("view_analytics"))
):
    """Analytics for the selected range. Everything is measured from the database: figures
    that cannot be measured (nothing resolved yet, no CSAT answers, ...) come back as null or
    an empty list so the UI can say so, rather than showing a placeholder that looks real."""
    from datetime import datetime, timedelta
    from app.api.agent import get_sla_policy
    from app.services import dashboard_stats as ds

    now = datetime.now(ds.TZ)
    since, until, prev_since, prev_until = ds.range_window(date_range, now)
    sla_policy = get_sla_policy(db)

    cur = ds.compute_period(db, sla_policy, since, until)
    prev = ds.compute_period(db, sla_policy, prev_since, prev_until) if prev_since is not None else None

    labels, created, resolved = ds.volume_series(db, date_range, since, now)
    from app.db.models import Conversation
    channel_query = db.query(Conversation.channel, func.count(Conversation.id)).group_by(Conversation.channel)
    if since is not None:
        channel_query = channel_query.filter(Conversation.created_at >= since)
    channels = [{"channel": channel or "web", "count": int(count)} for channel, count in channel_query.all()]

    # Rolling 7-day CSAT is independent of the selected range
    week = ds.compute_period(db, sla_policy, ds.to_utc_naive(now - timedelta(days=7)))

    csat_dist = cur["csat_distribution"]
    return {
        "rolling_weekly_csat": ds._fmt(week["csat_avg"], 2),
        "csat_avg_period": ds._fmt(cur["csat_avg"], 2),
        "avg_resolution_time_seconds": ds._fmt(cur["mttr_seconds"], 0),
        "one_touch_resolutions_pct": ds._fmt(cur["one_touch_pct"]),
        "first_response_time_seconds": ds._fmt(cur["first_response_seconds"], 0),
        "sla_compliance_rate_pct": ds._fmt(cur["sla_compliance_pct"]),
        "ai_deflection_rate_pct": ds._fmt(cur["ai_resolution_pct"]),
        "total_tickets_period": cur["volume"],
        "resolved_tickets_period": cur["resolved"],
        "ai_resolved_tickets_period": cur["ai_resolved"],
        "kpi_deltas": ds.deltas(cur, prev),
        "csat_distribution": [csat_dist[k] for k in (1, 2, 3, 4, 5)],
        "csat_responses": cur["csat_count"],
        "sentiment_breakdown": ds.sentiment_breakdown(db, since),
        "hourly_volume": created,
        "resolved_volume": resolved,
        "volume_labels": labels,
        "channel_breakdown": channels,
        "category_metrics": ds.category_metrics(db, since),
        "agent_leaderboard": ds.leaderboard(db, since),
        "tag_frequency": ds.top_tags(db, since),
    }


@router.get("/ai-telemetry")
async def get_tenant_ai_telemetry(
    agent_username: str | None = Query(default=None),
    hours: int = Query(default=168, ge=1, le=2160),
    limit: int = Query(default=40, ge=5, le=200),
    sort_by: str = Query(default="recent", pattern="^(recent|tokens|cost|latency)$"),
    agent: Agent = Depends(require_permission("view_analytics")),
):
    """Store AI token usage, USD cost, agent-wise leaderboard & latency breakdown."""
    from app.services.turn_telemetry import query_ai_telemetry_sync

    return await asyncio.to_thread(
        query_ai_telemetry_sync,
        tenant_id=agent.tenant_id,
        agent_username=agent_username.strip() if agent_username and agent_username.strip() else None,
        hours=hours,
        limit=limit,
        sort_by=sort_by,
    )


@router.get("/conversations/{session_id}/telemetry")
def get_conversation_ai_telemetry(
    session_id: str,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    """Per-conversation AI token, USD cost & step latency breakdown for Workspace Inbox."""
    from app.services.turn_telemetry import query_conversation_telemetry_sync

    conv = get_conversation_or_404(db, agent, session_id)
    return query_conversation_telemetry_sync(conv.session_id, tenant_id=conv.tenant_id)
