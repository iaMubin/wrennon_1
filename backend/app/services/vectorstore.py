"""
Vector store access: Pinecone for retrieval, Cohere for both
embeddings and reranking.

Embeddings are generated via Cohere's API (embed-english-v3.0) instead
of a local sentence-transformers model. This keeps RAM usage under the
512 MB limit on Render's free tier — sentence-transformers + PyTorch
alone would consume ~500 MB before any application code even loads.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import re
import time

from types import SimpleNamespace

import cohere
import httpx

from app.config import settings
from app.core.tracing import async_trace_span
from app.logger import logger
from app.services.circuit_breaker import cohere_breaker, pinecone_breaker
from app.services.cohere_embeddings import CohereEmbedder, CohereQueryEmbedder
from app.services.metrics import record_rag_query

MAX_PDF_PAGES = 500
_EMBED_BATCH_SIZE = 96
_EMBED_LRU_MAX = 256
_embed_lru: OrderedDict[str, tuple[float, list[float]]] = OrderedDict()

_doc_embedder = CohereEmbedder(
    api_key=settings.cohere_api_key,
    model_name="embed-english-v3.0",
    timeout=max(10.0, float(settings.cohere_embed_timeout_seconds or 6.0)),
)

_query_embedder = CohereQueryEmbedder(
    api_key=settings.cohere_api_key,
    model_name="embed-english-v3.0",
    timeout=float(settings.cohere_embed_timeout_seconds or 6.0),
)

_PINECONE_API_VERSION = "2025-10"


class PineconeRestIndex:
    """Minimal REST client for Pinecone data-plane endpoints without the orjson dependency."""

    def __init__(self, api_key: str, host: str, timeout: float = 10.0) -> None:
        base_url = (host or "").strip().rstrip("/")
        if base_url and not base_url.startswith(("http://", "https://")):
            base_url = f"https://{base_url}"
        self._client = httpx.Client(
            base_url=base_url,
            headers={
                "Api-Key": api_key,
                "Content-Type": "application/json",
                "X-Pinecone-Api-Version": _PINECONE_API_VERSION,
            },
            timeout=timeout,
        )

    def query(
        self,
        *,
        vector: list[float],
        top_k: int,
        include_metadata: bool = True,
        namespace: str = "",
    ) -> SimpleNamespace:
        body: dict = {
            "topK": top_k,
            "includeValues": False,
            "includeMetadata": include_metadata,
            "vector": vector,
        }
        if namespace:
            body["namespace"] = namespace
        resp = self._client.post("/query", json=body)
        resp.raise_for_status()
        raw_matches = (resp.json() or {}).get("matches") or []
        return SimpleNamespace(
            matches=[
                SimpleNamespace(
                    id=m.get("id"),
                    score=m.get("score"),
                    metadata=m.get("metadata") or {},
                )
                for m in raw_matches
            ]
        )

    def upsert(self, *, vectors: list[dict], namespace: str = "") -> dict:
        body: dict = {"vectors": vectors}
        if namespace:
            body["namespace"] = namespace
        resp = self._client.post("/vectors/upsert", json=body)
        resp.raise_for_status()
        return resp.json() or {}

    def delete(
        self,
        *,
        ids: list[str] | None = None,
        delete_all: bool = False,
        filter: dict | None = None,
        namespace: str = "",
    ) -> None:
        body: dict = {"namespace": namespace}
        if ids is not None:
            body["ids"] = ids
        if delete_all:
            body["deleteAll"] = True
        if filter is not None:
            body["filter"] = filter
        resp = self._client.post("/vectors/delete", json=body)
        resp.raise_for_status()


_index = None


def _get_index() -> PineconeRestIndex:
    global _index
    if _index is None:
        _index = PineconeRestIndex(
            api_key=settings.pinecone_api_key,
            host=settings.pinecone_host,
        )
    return _index

_cohere_client = None

def _get_cohere():
    global _cohere_client
    if _cohere_client is None:
        timeout = float(settings.cohere_rerank_timeout_seconds or 6.0)
        try:
            _cohere_client = cohere.AsyncClient(settings.cohere_api_key, timeout=timeout)
        except TypeError:
            _cohere_client = cohere.AsyncClient(settings.cohere_api_key)
    return _cohere_client

def namespace_for(tenant_id: str | None = None) -> str:
    """Pinecone namespace of a tenant. The default tenant keeps the legacy (empty)
    namespace so existing vectors stay valid; every other tenant is isolated in
    its own namespace and can never retrieve another tenant's documents."""
    from app.db.tenancy import DEFAULT_TENANT_ID, current_tenant

    tid = tenant_id or current_tenant.get() or DEFAULT_TENANT_ID
    return "" if tid == DEFAULT_TENANT_ID else f"t_{tid}"


async def retrieve_and_rerank(query: str, top_k: int = 3, include_internal: bool = True, tenant_id: str | None = None) -> list[dict]:
    """Retrieve candidate chunks from Pinecone, then rerank with Cohere.

    Returns:
        list of dicts, ordered by relevance, each shaped like:
        {"text": str, "relevance_score": float}
        Empty list if the collection has no documents yet.
    """
    start_time = time.time()
    rag_t0 = time.perf_counter()
    try:
        return await _retrieve_and_rerank_inner(query, top_k=top_k, include_internal=include_internal, tenant_id=tenant_id, start_time=start_time)
    finally:
        try:
            from app.services.turn_telemetry import active_turn_collector

            coll = active_turn_collector.get()
            if coll is not None:
                coll.add_rag_ms((time.perf_counter() - rag_t0) * 1000.0)
        except Exception as exc:
            logger.debug("Telemetry rag_ms update skipped: %s", exc)


def _embed_cache_key(query: str) -> str:
    norm = " ".join((query or "").lower().strip().split())
    digest = hashlib.sha256(f"{settings.cohere_api_key[-6:]}:{norm}".encode()).hexdigest()[:24]
    return f"rag_embed_v1:{digest}"


async def _get_cached_embedding(query: str) -> list[float] | None:
    key = _embed_cache_key(query)
    hit = _embed_lru.get(key)
    now = time.monotonic()
    if hit and hit[0] > now:
        _embed_lru.move_to_end(key)
        return hit[1]
    _embed_lru.pop(key, None)
    try:
        from app.api.agent import DummyRedis, get_redis

        r = get_redis()
        if not isinstance(r, DummyRedis):
            raw = await r.get(key)
            if raw:
                vec = json.loads(raw)
                if isinstance(vec, list) and len(vec) > 8:
                    _embed_lru[key] = (now + 300.0, vec)
                    while len(_embed_lru) > _EMBED_LRU_MAX:
                        _embed_lru.popitem(last=False)
                    return vec
    except Exception as exc:
        logger.debug("Embedding cache read skipped: %s", exc)
    return None


async def _set_cached_embedding(query: str, vec: list[float]) -> None:
    if not isinstance(vec, list) or len(vec) <= 8:
        return  # skip synthetic tiny test vectors so unit test monkeypatches stay isolated
    key = _embed_cache_key(query)
    _embed_lru[key] = (time.monotonic() + 300.0, vec)
    while len(_embed_lru) > _EMBED_LRU_MAX:
        _embed_lru.popitem(last=False)
    try:
        from app.api.agent import DummyRedis, get_redis

        r = get_redis()
        if not isinstance(r, DummyRedis):
            await r.set(key, json.dumps(vec), ex=86400)
    except Exception as exc:
        logger.debug("Embedding cache write skipped: %s", exc)


def sql_keyword_fallback_sync(
    query: str,
    *,
    top_k: int = 3,
    include_internal: bool = True,
    tenant_id: str | None = None,
) -> list[dict]:
    """Tier-3 local SQL fallback over published Help Center articles & approved KB gaps."""
    from app.db.models import KnowledgeArticle, KnowledgeGap
    from app.db.session import SessionLocal
    from app.db.tenancy import DEFAULT_TENANT_ID, bind_session, current_tenant

    tid = tenant_id or current_tenant.get() or DEFAULT_TENANT_ID
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", (query or "").lower())][:10]
    if not tokens:
        return []

    scored: list[tuple[float, str]] = []
    with SessionLocal() as db:
        bind_session(db, tid)
        articles = (
            db.query(KnowledgeArticle)
            .filter(KnowledgeArticle.tenant_id == tid, KnowledgeArticle.is_published == True)  # noqa: E712
            .limit(200)
            .all()
        )
        for art in articles:
            hay = f"{art.title or ''}\n{art.summary or ''}\n{art.body_md or ''}".lower()
            hits = sum(1 for tok in tokens if tok in hay)
            if hits:
                title_hits = sum(1 for tok in tokens if tok in (art.title or "").lower())
                score = min(0.95, 0.35 + (hits / len(tokens)) * 0.4 + title_hits * 0.1)
                snippet = f"{art.title}\n\n{(art.summary or '').strip()}\n{(art.body_md or '').strip()[:900]}".strip()
                scored.append((score, snippet))

        if include_internal:
            gaps = (
                db.query(KnowledgeGap)
                .filter(KnowledgeGap.tenant_id == tid, KnowledgeGap.status == "approved")
                .limit(100)
                .all()
            )
            for gap in gaps:
                body = (gap.published_text or gap.draft_article or "").strip()
                hay = f"{gap.question or ''}\n{body}".lower()
                hits = sum(1 for tok in tokens if tok in hay)
                if hits and body:
                    score = min(0.9, 0.3 + (hits / len(tokens)) * 0.4)
                    scored.append((score, f"{gap.question}\n{body[:900]}".strip()))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [{"text": text, "relevance_score": round(score, 4)} for score, text in scored[:top_k]]


async def _retrieve_and_rerank_inner(
    query: str,
    *,
    top_k: int,
    include_internal: bool,
    tenant_id: str | None,
    start_time: float,
) -> list[dict]:
    # Mock for local testing if API key is not configured
    if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
        logger.info("Using mocked knowledge base (Pinecone API key not set).")
        record_rag_query("mock")
        query_lower = query.lower()
        if "refund" in query_lower or "cancel" in query_lower:
            return [{"text": "Orders can be self-cancelled within 24 hours of placement. Once an order has shipped, it cannot be self-cancelled. Customers must request a refund through a support agent, who will process it manually.", "relevance_score": 0.99}]
        return [{"text": "We offer a 30-day return policy for most items. For other inquiries, please escalate to a human agent.", "relevance_score": 0.8}]

    async def _fallback_sql(reason: str) -> list[dict]:
        logger.warning("RAG degrading to SQL Help Center fallback (%s)", reason)
        hits = await asyncio.to_thread(
            sql_keyword_fallback_sync,
            query,
            top_k=top_k,
            include_internal=include_internal,
            tenant_id=tenant_id,
        )
        record_rag_query(f"sql_fallback_{reason}" if hits else reason)
        return hits

    if not cohere_breaker.allow_request() or not pinecone_breaker.allow_request():
        return await _fallback_sql("circuit_open")

    query_embedding = await _get_cached_embedding(query)
    if query_embedding is None:
        try:
            async with async_trace_span("cohere.embed_query"):
                query_embedding = await asyncio.to_thread(_query_embedder.embed_query, query)
            cohere_breaker.record_success()
            await _set_cached_embedding(query, query_embedding)
        except Exception as exc:
            cohere_breaker.record_failure()
            logger.warning("Cohere embed_query failed (%s)", type(exc).__name__)
            return await _fallback_sql("embed_error")
        logger.info(f"[TIMING] Cohere Embed Query took {time.time() - start_time:.3f}s")
    else:
        record_rag_query("embed_cache_hit")

    index = _get_index()
    namespace = namespace_for(tenant_id)

    def _pinecone_query(query_namespace: str):
        return index.query(
            vector=query_embedding,
            top_k=max(top_k * 3, 5),
            include_metadata=True,
            namespace=query_namespace,
        )

    pinecone_start = time.time()
    try:
        async with async_trace_span("pinecone.query", namespace=namespace or "default"):
            if namespace == "" and settings.pinecone_query_legacy_namespace:
                results, legacy_results = await asyncio.gather(
                    asyncio.to_thread(_pinecone_query, namespace),
                    asyncio.to_thread(_pinecone_query, "t_wrennon"),
                )
                matches = list(results.matches or [])
                seen_ids = {getattr(match, "id", None) for match in matches}
                matches.extend(match for match in (legacy_results.matches or []) if getattr(match, "id", None) not in seen_ids)
                matches.sort(key=lambda match: getattr(match, "score", 0.0) or 0.0, reverse=True)
            else:
                results = await asyncio.to_thread(_pinecone_query, namespace)
                matches = list(results.matches or [])
        pinecone_breaker.record_success()
    except Exception as exc:
        pinecone_breaker.record_failure()
        logger.warning("Pinecone query failed (%s)", type(exc).__name__)
        return await _fallback_sql("pinecone_error")
    logger.info(f"[TIMING] Pinecone Fetch took {time.time() - pinecone_start:.3f}s")

    if not matches:
        sql_hits = await asyncio.to_thread(
            sql_keyword_fallback_sync,
            query,
            top_k=top_k,
            include_internal=include_internal,
            tenant_id=tenant_id,
        )
        record_rag_query("sql_fallback_empty" if sql_hits else "empty")
        return sql_hits

    # Filter in Python (not via a Pinecone $ne filter): documents ingested before
    # the visibility field existed have no such key and must count as public.
    filtered_matches = [
        match
        for match in matches
        if "text" in match.metadata and (include_internal or match.metadata.get("visibility", "public") != "internal")
    ]
    candidates = [match.metadata["text"] for match in filtered_matches]
    if not candidates:
        record_rag_query("filtered_empty")
        return []

    cohere_client = _get_cohere()
    rerank_start = time.time()
    try:
        async with async_trace_span("cohere.rerank", docs=len(candidates)):
            reranked = await cohere_client.rerank(
                query=query,
                documents=candidates,
                top_n=top_k,
                model="rerank-english-v3.0",
            )
        cohere_breaker.record_success()
    except Exception as exc:
        cohere_breaker.record_failure()
        record_rag_query("rerank_fallback")
        logger.warning("Cohere rerank failed (%s); returning raw Pinecone vector matches.", type(exc).__name__)
        return [
            {
                "text": match.metadata["text"],
                "relevance_score": float(getattr(match, "score", 0.5) or 0.5),
            }
            for match in filtered_matches[:top_k]
        ]
    logger.info(f"[TIMING] Cohere Rerank took {time.time() - rerank_start:.3f}s")
    record_rag_query("hybrid_rerank")

    return [
        {"text": candidates[result.index], "relevance_score": result.relevance_score}
        for result in reranked.results
    ]

def delete_from_pinecone(gap_id: str, tenant_id: str | None = None) -> None:
    """Remove a previously inserted auto-generated article (unpublish / rollback)."""
    if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
        logger.info(f"Mocked removal of vector for: {gap_id}")
        return
    vector_id = "kb_" + gap_id   # a vector id, not SQL
    _get_index().delete(ids=[vector_id], namespace=namespace_for(tenant_id))
    logger.info(f"Removed KB article kb_{gap_id} from Pinecone")


def insert_into_pinecone(title: str, text: str, gap_id: str, approved_by: str | None = None, tenant_id: str | None = None):
    """Embeds and inserts a new KB article into Pinecone."""
    if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
        logger.info(f"Mocked insert into pinecone for: {title}")
        return

    # Use document embedding type for indexing
    embedding = _doc_embedder.embed_documents([text])[0]
    
    index = _get_index()
    index.upsert(
        namespace=namespace_for(tenant_id),
        vectors=[
            {
                "id": f"kb_{gap_id}",
                "values": embedding,
                "metadata": {
                    "title": title,
                    "text": text,
                    "source": "auto_generated_gap",
                    # Drafted from conversations: usable by the AI agent, never
                    # returned by the unauthenticated public search.
                    "visibility": "internal",
                    "approved_by": approved_by or "",
                }
            }
        ]
    )
    logger.info(f"Inserted new KB article into Pinecone: {title}")


def extract_text_from_file(file_path: str) -> str:
    """Extract raw text from PDF, Markdown, or plain text file (local disk or S3/R2)."""
    if str(file_path).startswith("s3://"):
        from app.services.uploads import get_storage

        key = str(file_path).removeprefix("s3://")
        raw = get_storage().get_bytes(key)
        if raw is None:
            raise FileNotFoundError(f"Source object not found in S3/R2 storage: {file_path}")
        suffix = Path(key).suffix.lower()
        if suffix == ".pdf":
            import fitz

            with fitz.open(stream=raw, filetype="pdf") as doc:
                if len(doc) > MAX_PDF_PAGES:
                    raise ValueError(f"PDF exceeds maximum allowed page limit ({MAX_PDF_PAGES})")
                return "\n\n".join(page.get_text() for page in doc)
        return raw.decode("utf-8", errors="replace")

    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Source file not found on disk: {file_path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(str(path)) as doc:
            if len(doc) > MAX_PDF_PAGES:
                raise ValueError(f"PDF exceeds maximum allowed page limit ({MAX_PDF_PAGES})")
            pages = [page.get_text() for page in doc]
        return "\n\n".join(pages)
    return path.read_text(encoding="utf-8", errors="replace")


def upsert_knowledge_document(
    doc_id: str,
    title: str,
    raw_text: str,
    *,
    tenant_id: str | None = None,
    visibility: str = "public",
) -> int:
    """Chunk a document, embed via Cohere, and upsert chunk vectors into Pinecone."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(chunk_size=800, chunk_overlap=150)
    chunks = [c.strip() for c in splitter.split_text(raw_text or "") if c and c.strip()]
    if not chunks:
        raise ValueError("No text extracted from document")

    if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
        logger.info("Mocked knowledge document indexing (%d chunks) for doc_id=%s", len(chunks), doc_id)
        return len(chunks)

    if not cohere_breaker.allow_request() or not pinecone_breaker.allow_request():
        raise RuntimeError("Vector or embedding circuit breaker is open")

    all_embeddings: list[list[float]] = []
    try:
        for i in range(0, len(chunks), _EMBED_BATCH_SIZE):
            batch = chunks[i : i + _EMBED_BATCH_SIZE]
            all_embeddings.extend(_doc_embedder.embed_documents(batch))
        cohere_breaker.record_success()
    except Exception:
        cohere_breaker.record_failure()
        raise

    index = _get_index()
    ns = namespace_for(tenant_id)
    vectors = [
        {
            "id": f"kbdoc_{doc_id}_{idx}",
            "values": vec,
            "metadata": {
                "doc_id": doc_id,
                "chunk_index": idx,
                "title": title,
                "text": chunk_text,
                "source": "kb_upload",
                "visibility": visibility,
            },
        }
        for idx, (chunk_text, vec) in enumerate(zip(chunks, all_embeddings))
    ]
    try:
        for i in range(0, len(vectors), 100):
            index.upsert(namespace=ns, vectors=vectors[i : i + 100])
        pinecone_breaker.record_success()
    except Exception:
        pinecone_breaker.record_failure()
        raise
    logger.info("Indexed %d chunk(s) into Pinecone for doc_id=%s namespace=%s", len(chunks), doc_id, ns or "default")
    return len(chunks)


def delete_knowledge_document(doc_id: str, chunk_count: int = 0, *, tenant_id: str | None = None) -> None:
    """Remove all Pinecone chunk vectors for a deleted KnowledgeSource document."""
    if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY":
        logger.info("Mocked removal of knowledge document vectors for doc_id=%s", doc_id)
        return
    ns = namespace_for(tenant_id)
    index = _get_index()
    max_chunks = max(int(chunk_count or 0), 32)
    ids = [f"kbdoc_{doc_id}_{i}" for i in range(max_chunks)]
    try:
        for i in range(0, len(ids), 100):
            index.delete(ids=ids[i : i + 100], namespace=ns)
    except Exception as exc:
        logger.debug("ID-based Pinecone delete fallback triggered for %s: %s", doc_id, exc)
    try:
        index.delete(filter={"doc_id": {"$eq": doc_id}}, namespace=ns)
    except Exception as exc:
        logger.debug("Filter-based Pinecone delete skipped for %s: %s", doc_id, exc)
