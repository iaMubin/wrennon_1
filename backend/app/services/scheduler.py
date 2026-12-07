"""Autonomous background workers & schedulers for Done-For-You zero-maintenance ops."""

from __future__ import annotations

import asyncio
import datetime as dt
import os

from app.config import settings
from app.db.session import SessionLocal
from app.logger import logger

_DLQ_ALERTED_IDS: set[str] = set()


def _is_test_runtime() -> bool:
    return settings.app_env == "test" or bool(os.environ.get("PYTEST_CURRENT_TEST"))


async def _upload_retention_loop() -> None:
    """Hourly sweep deleting uploads & expired JWT revocations past retention."""
    from app.auth.sessions import purge_expired_revocations
    from app.services.uploads import purge_expired_uploads

    def _purge_revocations() -> None:
        with SessionLocal() as _db:
            purge_expired_revocations(_db)

    while True:
        try:
            await asyncio.to_thread(purge_expired_uploads)
            await asyncio.to_thread(_purge_revocations)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Upload retention sweep failed: {e}")
        await asyncio.sleep(3600)


async def _conversation_retention_loop() -> None:
    """Daily, cluster-wide sweep of resolved conversations beyond retention."""
    from app.services import ratelimit
    from app.services.retention import purge_resolved_conversations

    if not settings.conversation_retention_days:
        return
    while True:
        try:
            if await ratelimit.hit("retention:daily-slot", 86400) == 1:
                await asyncio.to_thread(purge_resolved_conversations, settings.conversation_retention_days)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Conversation retention sweep failed: {e}")
        await asyncio.sleep(3600)


async def _llm_usage_retention_loop() -> None:
    """Daily cluster-wide cleanup of privacy-safe provider usage metadata."""
    if not settings.llm_usage_retention_days:
        return
    from app.services import ratelimit

    def _purge() -> None:
        from app.db.models import LLMUsageRecord

        with SessionLocal() as db:
            cutoff = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(
                days=settings.llm_usage_retention_days
            )
            db.query(LLMUsageRecord).filter(LLMUsageRecord.created_at < cutoff).delete(synchronize_session=False)
            db.commit()

    while True:
        try:
            if await ratelimit.hit("llm-usage-retention:daily-slot", 86400) == 1:
                await asyncio.to_thread(_purge)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("LLM usage retention sweep failed (%s)", type(e).__name__)
        await asyncio.sleep(3600)


async def run_sla_sweep_tick() -> int:
    """Detect & escalate breached SLA tickets across active tenants without requiring UI polling."""
    from app.db.models import Tenant
    from app.db.tenancy import bind_session, current_tenant
    from app.services.routing import sweep_sla_breaches

    def _sweep_sync() -> int:
        total = 0
        prev = current_tenant.get()
        try:
            with SessionLocal() as db:
                tenant_ids = [r[0] for r in db.query(Tenant.id).execution_options(skip_tenant_filter=True).all()]
                if not tenant_ids:
                    tenant_ids = ["default"]
                for tid in tenant_ids:
                    bind_session(db, tid)
                    breached = sweep_sla_breaches(db, tid)
                    total += len(breached)
                db.commit()
        finally:
            current_tenant.set(prev)
        return total

    return await asyncio.to_thread(_sweep_sync)


async def run_dlq_watchdog_tick() -> int:
    """Inspect dead-letter background jobs and dispatch external ops alert once per dead job."""
    from app.db.models import BackgroundJob
    from app.services.ops_backup_monitor import dispatch_ops_alert

    def _find_dead_sync() -> list[dict]:
        cutoff = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(hours=24)
        with SessionLocal() as db:
            rows = (
                db.query(BackgroundJob)
                .filter(BackgroundJob.status == "dead", BackgroundJob.updated_at >= cutoff)
                .order_by(BackgroundJob.updated_at.desc())
                .limit(20)
                .all()
            )
            return [
                {
                    "id": j.id,
                    "job_type": j.job_type,
                    "tenant_id": j.tenant_id,
                    "attempts": j.attempts,
                    "last_error": j.last_error,
                }
                for j in rows
                if j.id not in _DLQ_ALERTED_IDS
            ]

    fresh_dead = await asyncio.to_thread(_find_dead_sync)
    if not fresh_dead:
        return 0
    for item in fresh_dead:
        _DLQ_ALERTED_IDS.add(item["id"])
    if len(_DLQ_ALERTED_IDS) > 2000:
        _DLQ_ALERTED_IDS.clear()

    summary = ", ".join(f"{d['job_type']}({d['last_error'] or 'err'})" for d in fresh_dead[:5])
    await dispatch_ops_alert(
        "Background Job Exhausted Retries",
        "warning",
        f"{len(fresh_dead)} background job(s) entered dead-letter queue: {summary}",
        details={"count": len(fresh_dead), "sample_id": fresh_dead[0]["id"]},
    )
    return len(fresh_dead)


async def run_email_imap_sync_tick() -> int:
    """Autonomous polling loop for active IMAP email ChannelAccounts."""
    from app.api.omnichannel import sync_email_channel_account
    from app.db.models import ChannelAccount

    def _list_email_accounts_sync() -> list[tuple[str, str]]:
        with SessionLocal() as db:
            rows = (
                db.query(ChannelAccount)
                .execution_options(skip_tenant_filter=True)
                .filter(ChannelAccount.channel == "email", ChannelAccount.is_active == True)  # noqa: E712
                .all()
            )
            out: list[tuple[str, str]] = []
            for acc in rows:
                cfg = acc.config_json or {}
                if cfg.get("imap_host") or cfg.get("auto_sync_imap", True):
                    if cfg.get("imap_host"):
                        out.append((acc.tenant_id, acc.id))
            return out

    accounts = await asyncio.to_thread(_list_email_accounts_sync)
    synced = 0
    for tid, acc_id in accounts:
        try:
            res = await sync_email_channel_account(tid, acc_id, limit=25)
            synced += int(res.get("processed") or 0)
        except Exception as exc:
            logger.warning("Scheduled IMAP sync failed for account %s (%s)", acc_id, type(exc).__name__)
    return synced


async def _ops_automation_loop() -> None:
    """Cluster-wide uptime watchdog, SLA sweep, DLQ monitor, and verified daily backups."""
    from app.services import ratelimit
    from app.services.ops_backup_monitor import dispatch_ops_alert, run_automated_backup_sync, run_uptime_probe

    interval = max(30, int(settings.uptime_probe_interval_seconds or 120))
    while True:
        try:
            if not _is_test_runtime():
                if await ratelimit.hit("monitor:uptime:slot", interval) == 1:
                    await run_uptime_probe(trigger_alerts=True)
                if settings.enable_automated_backups and await ratelimit.hit("backup:daily:slot", 86400) == 1:
                    bk = await asyncio.to_thread(run_automated_backup_sync, trigger="app_daily_slot")
                    if bk.get("status") == "failed":
                        await dispatch_ops_alert(
                            "Automated Daily Backup Failed",
                            "critical",
                            str(bk.get("error") or "Backup failed without message"),
                            details={"engine": bk.get("engine"), "backup_id": bk.get("id")},
                            force=True,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Ops automation loop error (%s)", type(e).__name__)
        await asyncio.sleep(interval)


async def _sla_and_dlq_loop() -> None:
    """Autonomous SLA breach escalation & DLQ alerting loop."""
    from app.services import ratelimit

    sla_interval = max(20, int(settings.sla_sweep_interval_seconds or 60))
    dlq_interval = max(20, int(settings.dlq_alert_interval_seconds or 60))
    tick = min(sla_interval, dlq_interval)
    while True:
        try:
            if not _is_test_runtime():
                if await ratelimit.hit("sched:sla_sweep:slot", sla_interval) == 1:
                    count = await run_sla_sweep_tick()
                    if count:
                        logger.info("SLA sweep marked %d conversation(s) as breached", count)
                if await ratelimit.hit("sched:dlq_watchdog:slot", dlq_interval) == 1:
                    await run_dlq_watchdog_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("SLA/DLQ scheduler loop error (%s)", type(e).__name__)
        await asyncio.sleep(tick)


async def _imap_sync_loop() -> None:
    """Autonomous inbound IMAP polling loop."""
    from app.services import ratelimit

    interval = max(30, int(settings.email_imap_sync_interval_seconds or 120))
    while True:
        try:
            if not _is_test_runtime():
                if await ratelimit.hit("sched:imap_sync:slot", interval) == 1:
                    await run_email_imap_sync_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("IMAP auto-sync loop error (%s)", type(e).__name__)
        await asyncio.sleep(interval)


def start_background_loops(role: str | None = None) -> list[asyncio.Task]:
    """Start background workers/schedulers when RUN_ROLE is 'all' or 'worker'."""
    effective_role = (role or settings.run_role or "all").strip().lower()
    if effective_role == "web":
        logger.info("RUN_ROLE=web: background workers/schedulers skipped on this web instance.")
        return []

    from app.services.background_jobs import worker_loop

    return [
        asyncio.create_task(_upload_retention_loop(), name="upload_retention"),
        asyncio.create_task(_conversation_retention_loop(), name="conversation_retention"),
        asyncio.create_task(worker_loop(), name="background_job_worker"),
        asyncio.create_task(_llm_usage_retention_loop(), name="llm_usage_retention"),
        asyncio.create_task(_ops_automation_loop(), name="ops_automation"),
        asyncio.create_task(_sla_and_dlq_loop(), name="sla_dlq_scheduler"),
        asyncio.create_task(_imap_sync_loop(), name="imap_sync"),
    ]


async def stop_background_loops(tasks: list[asyncio.Task]) -> None:
    """Cancel background tasks and await full teardown without dangling tasks."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
