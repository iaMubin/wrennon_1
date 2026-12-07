"""Knowledge Base Management Endpoints.

Allows merchant managers to upload policy documents (PDF, TXT, MD), track
background Pinecone ingestion status, and delete documents with vector purging
and semantic cache invalidation.
"""

from __future__ import annotations

import asyncio
import datetime
import os
from pathlib import Path
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_manager
from app.config import settings
from app.db.models import Agent, KnowledgeSource
from app.db.session import get_db
from app.db.tenancy import DEFAULT_TENANT_ID, bind_session
from app.logger import logger
from app.services import background_jobs
from app.services.cache import invalidate_tenant_cache
from app.services.uploads import UPLOAD_DIR, get_storage
from app.services.vectorstore import delete_knowledge_document

router = APIRouter(prefix="/api/admin/kb", tags=["Knowledge Base"])

ALLOWED_EXTENSIONS = {".pdf", ".txt", ".md"}
MAX_FILE_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB ceiling
_CHUNK_SIZE = 64 * 1024


def _kb_local_dir() -> Path:
    base = Path(UPLOAD_DIR) / "kb_sources"
    base.mkdir(parents=True, exist_ok=True)
    return base


@router.post("/upload", status_code=status.HTTP_202_ACCEPTED)
async def upload_knowledge_document(
    background_tasks: BackgroundTasks,
    title: str = Form(..., min_length=1, max_length=255),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    manager: Agent = Depends(get_current_manager),
):
    """Upload a PDF/TXT/MD policy document, record in `knowledge_sources`, and enqueue durable ingestion."""
    tenant_id = manager.tenant_id or DEFAULT_TENANT_ID
    bind_session(db, tenant_id)
    filename = file.filename or "document.txt"
    ext = os.path.splitext(filename)[1].lower()

    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format '{ext}'. Allowed formats: {sorted(ALLOWED_EXTENSIONS)}",
        )

    doc_id = str(uuid.uuid4())
    total_read = 0
    chunks: list[bytes] = []
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > MAX_FILE_SIZE_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="File size exceeds maximum allowed 20 MB ceiling.",
            )
        chunks.append(chunk)

    content = b"".join(chunks)
    if ext == ".pdf" and b"%PDF-" not in content[:1024]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File contents do not match PDF format")

    if settings.storage_backend == "s3":
        kb_key = f"kb/{tenant_id}/{doc_id}{ext}"
        await asyncio.to_thread(get_storage().put_bytes, kb_key, content, file.content_type or "application/octet-stream")
        stored_ref = f"s3://{kb_key}"
        target_path: Path | None = None
    else:
        tenant_dir = _kb_local_dir() / str(tenant_id)
        tenant_dir.mkdir(parents=True, exist_ok=True)
        target_path = tenant_dir / f"{doc_id}{ext}"
        await asyncio.to_thread(target_path.write_bytes, content)
        stored_ref = str(target_path)

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    try:
        row = KnowledgeSource(
            doc_id=doc_id,
            tenant_id=tenant_id,
            title=title.strip(),
            file_path=stored_ref,
            status="queued",
            chunk_count=0,
            retry_count=0,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        job = background_jobs.enqueue(
            db,
            "ingest_knowledge_doc",
            {"doc_id": doc_id},
            f"kb_ingest:{doc_id}",
            tenant_id=tenant_id,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        try:
            if stored_ref.startswith("s3://"):
                await asyncio.to_thread(get_storage().delete_object, stored_ref.removeprefix("s3://"))
            elif target_path is not None and target_path.exists():
                target_path.unlink()
        except OSError:
            logger.debug("KB rollback file cleanup skipped for %s", doc_id)
        logger.error("Failed to record knowledge source %s: %s", doc_id, exc)
        raise HTTPException(status_code=500, detail="Database write failure")

    if hasattr(background_jobs, "process_job_now"):
        background_tasks.add_task(background_jobs.process_job_now, job.id)
    return {
        "status": "queued",
        "doc_id": doc_id,
        "title": title.strip(),
        "filename": filename,
    }


@router.get("", response_model=list[dict])
def list_knowledge_documents(
    db: Session = Depends(get_db),
    manager: Agent = Depends(get_current_manager),
):
    """List all uploaded knowledge base documents for the merchant."""
    tenant_id = manager.tenant_id or DEFAULT_TENANT_ID
    bind_session(db, tenant_id)
    rows = (
        db.query(KnowledgeSource)
        .filter(KnowledgeSource.tenant_id == tenant_id)
        .order_by(KnowledgeSource.created_at.desc())
        .all()
    )
    return [
        {
            "doc_id": r.doc_id,
            "title": r.title,
            "status": r.status,
            "chunk_count": int(r.chunk_count or 0),
            "retry_count": int(r.retry_count or 0),
            "last_error": r.last_error,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]


@router.delete("/{doc_id}")
async def delete_knowledge_document_endpoint(
    doc_id: str,
    db: Session = Depends(get_db),
    manager: Agent = Depends(get_current_manager),
):
    """Delete a knowledge document and purge its vectors from Pinecone + storage."""
    tenant_id = manager.tenant_id or DEFAULT_TENANT_ID
    bind_session(db, tenant_id)
    row = (
        db.query(KnowledgeSource)
        .filter(KnowledgeSource.doc_id == doc_id, KnowledgeSource.tenant_id == tenant_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")

    file_path = row.file_path
    chunk_count = int(row.chunk_count or 0)
    await asyncio.to_thread(delete_knowledge_document, doc_id, chunk_count, tenant_id=tenant_id)

    if file_path and file_path.startswith("s3://"):
        try:
            await asyncio.to_thread(get_storage().delete_object, file_path.removeprefix("s3://"))
        except Exception as exc:
            logger.debug("S3 KB object delete skipped for %s: %s", doc_id, exc)
    elif file_path and os.path.isfile(file_path):
        try:
            await asyncio.to_thread(os.remove, file_path)
        except OSError as exc:
            logger.debug("Local KB file delete skipped for %s: %s", doc_id, exc)

    db.delete(row)
    db.commit()
    await invalidate_tenant_cache(tenant_id)
    return {"status": "deleted", "success": True, "deleted": doc_id}
