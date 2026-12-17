"""Tests for Done-For-You architecture hardening (resiliency, fallbacks, schedulers, backups)."""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
from pathlib import Path
import types

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from app.config import Settings
from app.db.models import BackgroundJob, Conversation, KnowledgeArticle, LLMUsageRecord
from app.db.session import SessionLocal
from app.main import app

client = TestClient(app)


def test_config_dfu_fallback_and_strict_preflight():
    # OpenRouter with non-:free model satisfies fallback readiness
    s_with_or = Settings(
        groq_api_key="g",
        cohere_api_key="c",
        pinecone_api_key="p",
        pinecone_host="h",
        openrouter_api_key="or-key",
        openrouter_model="google/gemini-2.5-flash",
        _env_file=None,
    )
    assert s_with_or.openrouter_fallback_allowed is True
    crit, _ = s_with_or.get_dfu_readiness_issues()
    assert crit == []

    # Production with :free OpenRouter leaves zero active fallback -> critical DFU error when strict
    with pytest.raises(ValidationError):
        Settings(
            groq_api_key="g",
            cohere_api_key="c",
            pinecone_api_key="p",
            pinecone_host="h",
            app_env="production",
            _env_file=None,
            agent_password_hash="testhash",
            jwt_secret_key="x" * 40,
            database_url="postgresql://u:p@h/db",
            redis_url="redis://localhost:6379",
            cors_allowed_origins="https://shop.example.com",
            tenant_secrets_key=Fernet.generate_key().decode(),
            openrouter_api_key="or-key",
            openrouter_model="nvidia/nemotron-3.5-super-vl:free",
            strict_dfu_preflight=True,
        )


def test_sqlite_foreign_keys_pragma_enabled():
    import sqlite3
    from contextlib import closing
    from app.db.session import configure_sqlite_connection

    with closing(sqlite3.connect(":memory:")) as conn:
        configure_sqlite_connection(conn, "sqlite:///:memory:", enforce_foreign_keys=True)
        fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
        busy_row = conn.execute("PRAGMA busy_timeout").fetchone()
        tmp_row = conn.execute("PRAGMA temp_store").fetchone()
        assert fk_row is not None and fk_row[0] == 1
        assert busy_row is not None and busy_row[0] == 5000
        assert tmp_row is not None and tmp_row[0] == 2  # MEMORY


def test_llm_stage_timeout_and_nonblocking_telemetry(monkeypatch):
    from app.services import llm, metrics, telemetry
    from app.services.circuit_breaker import groq_breaker, openrouter_breaker

    groq_breaker.reset()
    openrouter_breaker.reset()

    # Regression check: _tracked_chat_completion accepts model=... in kwargs without TypeError
    class FakeCompletions:
        async def create(self, **kwargs):
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"ok:{kwargs.get('model')}"))],
                usage=types.SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5),
            )

    fake_client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=FakeCompletions()))
    resp = asyncio.run(
        llm._tracked_chat_completion(
            "groq", fake_client, "openai/gpt-oss-120b", model="openai/gpt-oss-120b", messages=[]
        )
    )
    assert resp.choices[0].message.content == "ok:openai/gpt-oss-120b"
    metrics.record_ai_turn("ok", 0.25)

    # Standardized reasoning budget guarantees non-truncated JSON & classification tokens
    assert llm._effective_max_tokens("openai/gpt-oss-120b", 10, is_json=False) >= 600
    assert llm._effective_max_tokens("nvidia/nemotron-3.5-super-vl:free", 600, is_json=True) >= 1200
    assert llm._effective_max_tokens("llama-3.3-70b-versatile", 150, is_json=False) == 150
    assert llm._openrouter_should_retry(ValueError("OpenRouter returned empty JSON response")) is False

    async def slow_groq(*args, **kwargs):
        await asyncio.sleep(5)
        return "never"

    monkeypatch.setattr(llm.settings, "llm_stage_timeout_seconds", 0.05)
    monkeypatch.setattr(llm, "_safe_groq_call", slow_groq)
    monkeypatch.setattr(llm, "_openrouter_allowed", False)

    out = asyncio.run(llm._safe_llm_call([{"role": "user", "content": "hi"}], purpose="unit_timeout"))
    assert out == ""

    # Non-blocking telemetry queue persists cleanly on flush
    async def run_telemetry_flush():
        telemetry.enqueue_llm_usage(
            provider="groq",
            model="test-model-dfu",
            usage=types.SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
            started_at=0.0,
        )
        await telemetry.flush_llm_usage_queue()

    asyncio.run(run_telemetry_flush())
    with SessionLocal() as db:
        rec = (
            db.query(LLMUsageRecord)
            .filter(LLMUsageRecord.model == "test-model-dfu")
            .order_by(LLMUsageRecord.id.desc())
            .first()
        )
        assert rec is not None
        assert rec.total_tokens == 18
        db.delete(rec)
        db.commit()


def test_rag_rerank_failure_degrades_to_raw_pinecone_and_circuit_open_uses_sql(monkeypatch):
    from app.services import vectorstore as vs
    from app.services.circuit_breaker import cohere_breaker, pinecone_breaker

    cohere_breaker.reset()
    pinecone_breaker.reset()
    monkeypatch.setattr(vs.settings, "pinecone_api_key", "real-pinecone-key")
    monkeypatch.setattr(vs.settings, "pinecone_query_legacy_namespace", False)
    monkeypatch.setattr(vs._query_embedder, "embed_query", lambda q: [0.2])

    match = types.SimpleNamespace(metadata={"text": "Raw pinecone warranty doc", "visibility": "public"}, score=0.88)
    queried_namespaces = []

    class DummyIdx:
        def query(self, **kwargs):
            queried_namespaces.append(kwargs.get("namespace"))
            return types.SimpleNamespace(matches=[match])

    monkeypatch.setattr(vs, "_get_index", lambda: DummyIdx())

    class BrokenCohere:
        async def rerank(self, **kwargs):
            raise RuntimeError("Cohere rerank down")

    monkeypatch.setattr(vs, "_get_cohere", lambda: BrokenCohere())

    # Tier 2: Cohere rerank outage still returns raw Pinecone candidate & single namespace queried
    tier2 = asyncio.run(vs.retrieve_and_rerank("warranty check", top_k=3, include_internal=False))
    assert queried_namespaces == [""]
    assert len(tier2) == 1
    assert "Raw pinecone warranty doc" in tier2[0]["text"]

    # Tier 3: With Pinecone circuit open, falls back cleanly to SQL KnowledgeArticle + /api/public/kb/search stays 200
    with SessionLocal() as db:
        art = KnowledgeArticle(
            tenant_id="default",
            slug="dfu-fallback-shipping",
            category="Shipping",
            title="Express Drone Shipping Policy",
            summary="Same day fulfillment for VIP orders.",
            body_md="Express shipping delivers within 24 hours across metro areas.",
            is_published=True,
        )
        db.add(art)
        db.commit()
        art_id = art.id

    try:
        for _ in range(pinecone_breaker.failure_threshold):
            pinecone_breaker.record_failure()

        tier3 = asyncio.run(vs.retrieve_and_rerank("express shipping", top_k=3, include_internal=False, tenant_id="default"))
        assert any("Express Drone Shipping Policy" in r["text"] for r in tier3)

        r = client.get("/api/public/kb/search", params={"q": "express shipping"})
        assert r.status_code == 200
        assert any("Express Drone Shipping Policy" in row["text"] for row in r.json()["results"])
    finally:
        pinecone_breaker.reset()
        cohere_breaker.reset()
        with SessionLocal() as db:
            db.query(KnowledgeArticle).filter(KnowledgeArticle.id == art_id).delete()
            db.commit()


def test_semantic_cache_normalizes_punctuation_and_guards_order_ids(monkeypatch):
    from app.services import cache

    # Exercise in-memory normalized + safe FAQ cache outside PYTEST bypass
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    cache._local_cache.clear()

    async def exercise():
        await cache.set_cache("What is your return shipping policy?", "30-day free returns!", ttl=120)
        # Case/punctuation variations hit exact normalized key
        assert await cache.get_cache("what is your return shipping policy") == "30-day free returns!"
        # Paraphrase with >=3 non-stop tokens hits fuzzy FAQ index
        assert await cache.get_cache("your return shipping policy details") == "30-day free returns!"

        # Order-specific queries containing digits MUST NOT cross-match another order ID
        await cache.set_cache("where is order status 1001", "Order 1001 shipped.", ttl=120)
        assert await cache.get_cache("where is order status 1002") is None

        await cache.invalidate_tenant_cache("default")
        assert await cache.get_cache("what is your return shipping policy") is None

    asyncio.run(exercise())


def test_backup_verification_and_corruption_detection(tmp_path: Path):
    from app.services.ops_backup_monitor import _verify_backup_archive, run_automated_backup_sync

    bk = run_automated_backup_sync(trigger="unit_dfu", backup_dir=str(tmp_path))
    assert bk["status"] == "ok"
    if bk["engine"] == "sqlite":
        assert bk["verified"] is True
        bad_file = tmp_path / "corrupt.sqlite.gz"
        bad_file.write_bytes(gzip.compress(b"not a valid sqlite database"))
        ok, err = _verify_backup_archive(bad_file, None, "sqlite")
        assert ok is False
        assert err


def test_scheduler_sla_sweep_dlq_alert_and_web_role(monkeypatch):
    from app.services import scheduler

    # Web role must NOT spawn cluster background loops
    assert scheduler.start_background_loops("web") == []

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    sid = "sess_dfu_sla_test"
    job_id = "job_dfu_dlq_test"
    with SessionLocal() as db:
        conv = Conversation(
            session_id=sid,
            short_id="DFU01",
            tenant_id="default",
            resolved=False,
            priority="normal",
            sla_due_at=now - dt.timedelta(minutes=10),
        )
        job = BackgroundJob(
            id=job_id,
            tenant_id="default",
            job_type="deliver_webhook",
            payload_json="{}",
            dedupe_key=f"dedupe_{job_id}",
            status="dead",
            attempts=8,
            max_attempts=8,
            last_error="ConnectionError",
        )
        db.add_all([conv, job])
        db.commit()

    captured_alerts: list[tuple[str, str]] = []

    async def fake_alert(title, severity, message, **kwargs):
        captured_alerts.append((title, severity))
        return {"sent": True}

    monkeypatch.setattr("app.services.ops_backup_monitor.dispatch_ops_alert", fake_alert)
    try:
        breached_count = asyncio.run(scheduler.run_sla_sweep_tick())
        assert breached_count >= 1
        with SessionLocal() as db:
            c = db.query(Conversation).filter(Conversation.session_id == sid).first()
            assert c is not None and c.sla_breached_at is not None and c.priority == "high"

        dead_alerted = asyncio.run(scheduler.run_dlq_watchdog_tick())
        assert dead_alerted >= 1
        assert captured_alerts and "Exhausted Retries" in captured_alerts[0][0]
    finally:
        with SessionLocal() as db:
            db.query(Conversation).filter(Conversation.session_id == sid).delete()
            db.query(BackgroundJob).filter(BackgroundJob.id == job_id).delete()
            db.commit()


def test_websocket_pubsub_auto_reconnect_and_graceful_shutdown(monkeypatch):
    from app.realtime import connection_manager as cm_mod

    mgr = cm_mod.ConnectionManager()
    sent_payloads: list[dict] = []
    closed_codes: list[int] = []

    class DummyWS:
        async def send_json(self, payload):
            sent_payloads.append(payload)

        async def close(self, code=1000, reason=""):
            closed_codes.append(code)

    attempts = {"n": 0}

    class FakeSub:
        def __init__(self, fail_first: bool):
            self.fail_first = fail_first

        async def __aenter__(self):
            attempts["n"] += 1
            if self.fail_first and attempts["n"] == 1:
                raise ConnectionError("Transient Redis blip")
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if attempts["n"] == 2:
                attempts["n"] += 1
                return types.SimpleNamespace(message='{"type":"ping_recovery"}')
            await asyncio.sleep(0.05)
            raise StopAsyncIteration

    monkeypatch.setattr(cm_mod.broadcast, "subscribe", lambda ch: FakeSub(fail_first=True))

    async def run_ws_resilience():
        ws = DummyWS()
        await mgr.connect_customer("sess_reconnect_test", ws)
        await asyncio.sleep(1.25)
        assert {"type": "ping_recovery"} in sent_payloads
        await mgr.close_all(code=1001)
        assert 1001 in closed_codes

    asyncio.run(run_ws_resilience())


def test_primary_timeout_runs_fallback_within_stage_budget(monkeypatch):
    from app.services import llm
    from app.services.circuit_breaker import groq_breaker, openrouter_breaker

    groq_breaker.reset()
    openrouter_breaker.reset()

    async def slow_openrouter(*args, **kwargs):
        await asyncio.sleep(5)
        return "too-late"

    async def fast_groq(*args, **kwargs):
        return "fallback-ok"

    monkeypatch.setattr(llm.settings, "llm_stage_timeout_seconds", 0.3)
    monkeypatch.setattr(llm, "_openrouter_client", object())
    monkeypatch.setattr(llm, "_openrouter_allowed", True)
    monkeypatch.setattr(llm.settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "openrouter_model", "google/gemini-2.5-flash")
    monkeypatch.setattr(llm, "_safe_openrouter_call", slow_openrouter)
    monkeypatch.setattr(llm, "_safe_groq_call", fast_groq)

    out = asyncio.run(
        llm._safe_llm_call(
            [{"role": "user", "content": "wanna talk with a human agent"}],
            prefer_openrouter=True,
            purpose="fallback_budget_test",
        )
    )
    assert out == "fallback-ok"


def test_phase3_drops_stale_reply_when_newer_human_message_exists():
    from fastapi.testclient import TestClient
    from app.db.models import Conversation, Message
    from app.main import app
    from app.realtime.websocket_routes import _sync_phase1, _sync_phase3, _sync_setup_conversation

    c = TestClient(app)
    sid = c.post("/api/chat/init").json()["session_id"]
    _sync_setup_conversation(sid)
    first = _sync_phase1(sid, "Where is my order?")
    assert first is not None

    # Same human message count writes cleanly
    turn_gen = {"value": 1}
    ok = _sync_phase3(sid, "First reply", None, 1, turn_gen, expected_human_msg_count=1)
    assert ok is not None

    # A newer human message arrives (even across reconnect / fresh connection) -> stale turn drops
    second = _sync_phase1(sid, "wanna talk with a human agent")
    assert second is not None
    dropped = _sync_phase3(sid, "Stale reply after reconnect", None, 1, turn_gen, expected_human_msg_count=1)
    assert dropped is None
    with SessionLocal() as db:
        conv = db.query(Conversation).filter_by(session_id=sid).first()
        stale = db.query(Message).filter_by(conversation_id=conv.id, content="Stale reply after reconnect").all()
        assert stale == []


def test_pinecone_rest_index_client_roundtrip():
    import json
    import httpx
    from app.services.vectorstore import PineconeRestIndex

    seen_requests: list[tuple[str, str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((
            request.method,
            str(request.url),
            dict(request.headers),
            json.loads(request.content.decode("utf-8")),
        ))
        if request.url.path == "/query":
            return httpx.Response(
                200,
                json={"matches": [{"id": "kb_1", "score": 0.91, "metadata": {"text": "Return window 30 days"}}]},
            )
        if request.url.path == "/vectors/upsert":
            return httpx.Response(200, json={"upsertedCount": 1})
        return httpx.Response(200, json={})

    idx = PineconeRestIndex(api_key="pc-test-key", host="demo-idx.svc.pinecone.io")
    idx._client = httpx.Client(
        base_url="https://demo-idx.svc.pinecone.io",
        headers=idx._client.headers,
        transport=httpx.MockTransport(handler),
    )

    q_res = idx.query(vector=[0.1, 0.2], top_k=3, namespace="t_demo")
    assert len(q_res.matches) == 1
    assert q_res.matches[0].id == "kb_1"
    assert q_res.matches[0].metadata["text"] == "Return window 30 days"

    up_res = idx.upsert(vectors=[{"id": "kb_1", "values": [0.1, 0.2], "metadata": {"text": "hi"}}], namespace="t_demo")
    assert up_res["upsertedCount"] == 1

    idx.delete(ids=["kb_1"], namespace="t_demo")

    assert [r[1] for r in seen_requests] == [
        "https://demo-idx.svc.pinecone.io/query",
        "https://demo-idx.svc.pinecone.io/vectors/upsert",
        "https://demo-idx.svc.pinecone.io/vectors/delete",
    ]
    assert seen_requests[0][2]["api-key"] == "pc-test-key"
    assert seen_requests[0][2]["x-pinecone-api-version"] == "2025-10"
    assert seen_requests[0][3]["namespace"] == "t_demo"
    assert seen_requests[2][3] == {"namespace": "t_demo", "ids": ["kb_1"]}
