"""Small database-backed job queue for reliability-critical support work."""

from __future__ import annotations

import asyncio
import datetime as dt
import json

from sqlalchemy import or_

from app.db.models import BackgroundJob
from app.db.session import SessionLocal
from app.logger import logger

LEASE_SECONDS = 180


def enqueue(db, job_type: str, payload: dict, dedupe_key: str, tenant_id: str = "default") -> BackgroundJob:
    existing = db.query(BackgroundJob).filter_by(dedupe_key=dedupe_key).first()
    if existing:
        return existing
    job = BackgroundJob(
        tenant_id=tenant_id, job_type=job_type, payload_json=json.dumps(payload),
        dedupe_key=dedupe_key,
    )
    db.add(job)
    return job


def _claim_due_jobs(limit: int = 10) -> list[dict]:
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    claimed: list[dict] = []
    with SessionLocal() as db:
        candidates = (
            db.query(BackgroundJob.id)
            .filter(or_(
                (BackgroundJob.status == "queued") & (BackgroundJob.run_after <= now),
                (BackgroundJob.status == "processing") & (BackgroundJob.lease_expires_at <= now),
            ))
            .order_by(BackgroundJob.run_after, BackgroundJob.created_at)
            .limit(limit)
            .all()
        )
        for (job_id,) in candidates:
            updated = (
                db.query(BackgroundJob)
                .filter(BackgroundJob.id == job_id)
                .filter(or_(
                    (BackgroundJob.status == "queued") & (BackgroundJob.run_after <= now),
                    (BackgroundJob.status == "processing") & (BackgroundJob.lease_expires_at <= now),
                ))
                .update({
                    "status": "processing", "attempts": BackgroundJob.attempts + 1,
                    "lease_expires_at": now + dt.timedelta(seconds=LEASE_SECONDS), "updated_at": now,
                }, synchronize_session=False)
            )
            if updated:
                job = db.get(BackgroundJob, job_id)
                claimed.append({
                    "id": job.id, "tenant_id": job.tenant_id, "job_type": job.job_type,
                    "payload_json": job.payload_json, "attempts": job.attempts,
                    "max_attempts": job.max_attempts,
                })
        db.commit()
    return claimed


def _claim_job_by_id(job_id: str) -> dict | None:
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    with SessionLocal() as db:
        updated = (
            db.query(BackgroundJob)
            .filter(BackgroundJob.id == job_id)
            .filter(or_(
                (BackgroundJob.status == "queued") & (BackgroundJob.run_after <= now),
                (BackgroundJob.status == "processing") & (BackgroundJob.lease_expires_at <= now),
            ))
            .update({
                "status": "processing",
                "attempts": BackgroundJob.attempts + 1,
                "lease_expires_at": now + dt.timedelta(seconds=LEASE_SECONDS),
                "updated_at": now,
            }, synchronize_session=False)
        )
        if not updated:
            return None
        job = db.get(BackgroundJob, job_id)
        db.commit()
        if not job:
            return None
        return {
            "id": job.id,
            "tenant_id": job.tenant_id,
            "job_type": job.job_type,
            "payload_json": job.payload_json,
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
        }


async def process_job_now(job_id: str) -> None:
    """Fast-path dispatch for latency-sensitive jobs triggered via BackgroundTasks."""
    job = await asyncio.to_thread(_claim_job_by_id, job_id)
    if job:
        await _run_job(job)


def _ingest_knowledge_doc_sync(doc_id: str, tenant_id: str) -> int:
    from app.db.models import KnowledgeSource
    from app.db.tenancy import bind_session, current_tenant
    from app.services.metrics import record_kb_ingestion
    from app.services.vectorstore import extract_text_from_file, upsert_knowledge_document

    prev_tenant = current_tenant.get()
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            ks = (
                db.query(KnowledgeSource)
                .filter(KnowledgeSource.doc_id == doc_id, KnowledgeSource.tenant_id == tenant_id)
                .first()
            )
            if not ks:
                return 0
            title = ks.title
            file_path = ks.file_path
            ks.status = "processing"
            ks.updated_at = now
            db.commit()

        try:
            raw_text = extract_text_from_file(file_path)
            chunk_count = upsert_knowledge_document(doc_id, title, raw_text, tenant_id=tenant_id)
        except Exception as exc:
            err_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            with SessionLocal() as db:
                bind_session(db, tenant_id)
                ks = (
                    db.query(KnowledgeSource)
                    .filter(KnowledgeSource.doc_id == doc_id, KnowledgeSource.tenant_id == tenant_id)
                    .first()
                )
                if ks:
                    ks.status = "failed"
                    ks.last_error = f"{type(exc).__name__}: {exc}"[:500]
                    ks.retry_count = int(ks.retry_count or 0) + 1
                    ks.updated_at = err_now
                    db.commit()
            record_kb_ingestion("failed")
            raise

        done_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            ks = (
                db.query(KnowledgeSource)
                .filter(KnowledgeSource.doc_id == doc_id, KnowledgeSource.tenant_id == tenant_id)
                .first()
            )
            if ks:
                ks.status = "indexed"
                ks.chunk_count = chunk_count
                ks.last_error = None
                ks.updated_at = done_now
                db.commit()
        record_kb_ingestion("indexed")
        return chunk_count
    finally:
        current_tenant.set(prev_tenant)


def _finish_job(job_id: str, *, error: Exception | None = None, attempts: int = 1, max_attempts: int = 8) -> None:
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    with SessionLocal() as db:
        job = db.query(BackgroundJob).filter_by(id=job_id).first()
        if not job:
            return
        job.lease_expires_at = None
        job.updated_at = now
        if error is None:
            job.status = "completed"
            job.last_error = None
        elif attempts >= max_attempts:
            job.status = "dead"
            job.last_error = type(error).__name__[:80]
            logger.error(
                "Background job %s (type=%s, tenant=%s) exhausted %d attempts and moved to dead-letter queue (%s)",
                job.id, job.job_type, job.tenant_id, attempts, job.last_error,
            )
        else:
            # Capped exponential backoff avoids rapid hot loops after an outage.
            seconds = min(30 * (2 ** max(0, attempts - 1)), 6 * 3600)
            job.status = "queued"
            job.run_after = now + dt.timedelta(seconds=seconds)
            job.last_error = type(error).__name__[:80]
        db.commit()


async def _run_job(job: dict) -> None:
    from app.db.tenancy import current_tenant

    token = current_tenant.set(job["tenant_id"])
    try:
        if job["job_type"] == "qa_resolved_conversation":
            from app.services.qa import process_resolved_conversation_tasks
            payload = json.loads(job["payload_json"])
            await process_resolved_conversation_tasks(payload["conversation_id"])
        elif job["job_type"] == "channel_agent_reply":
            from app.services.channel_delivery import deliver_agent_reply
            payload = json.loads(job["payload_json"])
            await deliver_agent_reply(payload["message_id"])
        elif job["job_type"] == "ingest_knowledge_doc":
            from app.core.tracing import async_trace_span
            from app.services.cache import invalidate_tenant_cache
            payload = json.loads(job["payload_json"])
            async with async_trace_span("kb.ingest_document", doc_id=payload.get("doc_id"), tenant_id=job["tenant_id"]):
                await asyncio.to_thread(_ingest_knowledge_doc_sync, payload["doc_id"], job["tenant_id"])
            try:
                await invalidate_tenant_cache(job["tenant_id"])
            except Exception as exc:
                logger.debug("Cache invalidation skipped after KB ingest: %s", exc)
        elif job["job_type"] == "deliver_webhook":
            from app.services.webhooks import deliver_webhook_delivery
            payload = json.loads(job["payload_json"])
            await deliver_webhook_delivery(
                payload["delivery_id"],
                payload.get("tenant_id") or job["tenant_id"],
            )
        else:
            raise ValueError("Unsupported background job type")
    except Exception as exc:
        logger.warning("Background job %s failed (%s)", job["id"], type(exc).__name__)
        await asyncio.to_thread(
            _finish_job, job["id"], error=exc, attempts=job["attempts"], max_attempts=job["max_attempts"]
        )
    else:
        await asyncio.to_thread(_finish_job, job["id"])
    finally:
        current_tenant.reset(token)


async def worker_loop() -> None:
    """Poll durable due jobs. Database leases permit several web workers safely."""
    while True:
        try:
            jobs = await asyncio.to_thread(_claim_due_jobs)
            if jobs:
                await asyncio.gather(*(_run_job(job) for job in jobs))
            else:
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background job poll failed (%s)", type(exc).__name__)
            await asyncio.sleep(5)
