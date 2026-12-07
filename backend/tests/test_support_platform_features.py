"""Regression coverage for the single-merchant support feature slices."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.db.models import AutomationRule, BackgroundJob, Conversation, LLMUsageRecord, Message
from app.db.session import SessionLocal
from app.limiter import limiter
from app.services import automation_rules, background_jobs


def test_llm_usage_persists_only_metadata_and_estimates_configured_cost(db, monkeypatch):
    monkeypatch.setattr(settings, "llm_pricing_json", '{"test-model":{"input_usd_per_1m":2,"output_usd_per_1m":4}}')
    from app.services.telemetry import persist_llm_usage, request_id_context
    token = request_id_context.set("req-test-123")
    try:
        persist_llm_usage(
            provider="test-provider", model="test-model",
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500, total_tokens=1500),
            started_at=__import__("time").perf_counter() - 0.02,
        )
    finally:
        request_id_context.reset(token)

    row = db.query(LLMUsageRecord).filter_by(request_id="req-test-123", model="test-model").one()
    assert row.provider == "test-provider" and row.status == "success"
    assert row.prompt_tokens == 1000 and row.completion_tokens == 500 and row.total_tokens == 1500
    assert abs(row.estimated_cost_usd - 0.004) < 1e-10 and row.latency_ms >= 20
    assert not hasattr(row, "prompt") and not hasattr(row, "customer_email")
    from app.api.analytics import llm_usage
    report = llm_usage(days=30, db=db, agent=None)
    item = next(group for group in report["groups"] if group["model"] == "test-model")
    assert report["calls"] >= 1 and item["estimated_cost_usd"] == row.estimated_cost_usd


def test_automation_rules_apply_only_allowlisted_actions(db):
    conv = Conversation(session_id=f"automation-{uuid.uuid4().hex}", priority="normal")
    db.add(conv)
    db.flush()
    rule = AutomationRule(
        name=f"Urgent handoff {uuid.uuid4().hex[:8]}", event="handoff_requested",
        conditions_json="{}", actions_json=json.dumps([
            {"type": "set_priority", "value": "urgent"}, {"type": "add_tag", "value": "needs-review"},
        ]), created_by="test",
    )
    db.add(rule)
    db.flush()
    assert automation_rules.run_automations(db, conv, "handoff_requested") == [rule.id]
    assert conv.priority == "urgent" and json.loads(conv.tags) == ["needs-review"]
    with __import__("pytest").raises(ValueError):
        automation_rules.validate_rule("customer_message", {}, [{"type": "issue_refund", "value": 20}])


def test_background_job_retry_and_dead_letter(db):
    key = f"test-job:{uuid.uuid4().hex}"
    job = background_jobs.enqueue(db, "qa_resolved_conversation", {"conversation_id": "c1"}, key)
    db.commit()
    claimed = [j for j in background_jobs._claim_due_jobs() if j["id"] == job.id]
    assert len(claimed) == 1 and claimed[0]["attempts"] == 1
    background_jobs._finish_job(job.id, error=RuntimeError("provider failed"), attempts=1, max_attempts=3)
    with SessionLocal() as verify:
        row = verify.query(BackgroundJob).filter_by(id=job.id).one()
        assert row.status == "queued" and row.last_error == "RuntimeError" and row.run_after > row.created_at
    background_jobs._finish_job(job.id, error=RuntimeError("provider failed"), attempts=3, max_attempts=3)
    with SessionLocal() as verify:
        assert verify.query(BackgroundJob).filter_by(id=job.id).one().status == "dead"


def test_channel_ingress_signature_and_message_idempotency(monkeypatch):
    monkeypatch.setattr(settings, "channel_webhook_secret", "test-channel-secret-32-bytes-minimum")
    from app.api.channel_ingress import router
    from app.realtime.connection_manager import manager

    async def no_broadcast(_payload):
        return None

    monkeypatch.setattr(manager, "broadcast_to_agents", no_broadcast)
    test_app = FastAPI()
    test_app.state.limiter = limiter
    test_app.include_router(router)
    client = TestClient(test_app)
    body = json.dumps({
        "external_conversation_id": "provider-thread-42",
        "external_message_id": "provider-message-42",
        "text": "Could you help with my order?",
        "customer_email": "buyer@example.com",
    }, separators=(",", ":")).encode()
    signature = hmac.new(settings.channel_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "X-Wrennon-Signature": f"sha256={signature}"}
    first = client.post("/api/channels/whatsapp/inbound", content=body, headers=headers)
    second = client.post("/api/channels/whatsapp/inbound", content=body, headers=headers)
    assert first.status_code == second.status_code == 202
    assert first.json()["duplicate"] is False and second.json()["duplicate"] is True
    with SessionLocal() as db:
        conv = db.query(Conversation).filter_by(channel="whatsapp", external_conversation_id="provider-thread-42").one()
        assert conv.handoff_active and not conv.resolved
        assert db.query(Message).filter_by(channel="whatsapp", external_message_id="provider-message-42").count() == 1
    bad = client.post("/api/channels/email/inbound", content=body, headers={**headers, "X-Wrennon-Signature": "sha256=bad"})
    assert bad.status_code == 401


def test_channel_agent_reply_uses_signed_idempotent_relay(db, monkeypatch):
    import asyncio
    from app.db.models import Conversation, Message
    from app.services.channel_delivery import deliver_agent_reply

    monkeypatch.setattr(settings, "channel_outbound_url", "https://relay.example.test/outbound")
    monkeypatch.setattr(settings, "channel_outbound_secret", "test-outbound-secret-32-bytes-minimum")
    conv = Conversation(
        session_id=f"outbound-{uuid.uuid4().hex}", channel="email",
        external_conversation_id="mail-thread-7",
    )
    db.add(conv)
    db.flush()
    msg = Message(conversation_id=conv.id, sender="agent", content="Thanks, we can help.", channel="email")
    db.add(msg)
    db.commit()
    db.refresh(msg)

    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, content, headers):
            captured.update(url=url, content=content, headers=headers)
            return FakeResponse()

    monkeypatch.setattr("app.services.channel_delivery.httpx.AsyncClient", FakeClient)
    asyncio.run(deliver_agent_reply(msg.id))
    body = json.loads(captured["content"])
    signature = hmac.new(settings.channel_outbound_secret.encode(), captured["content"], hashlib.sha256).hexdigest()
    assert body == {
        "channel": "email", "external_conversation_id": "mail-thread-7",
        "external_message_id": msg.id, "text": "Thanks, we can help.",
    }
    assert captured["headers"]["X-Wrennon-Signature"] == f"sha256={signature}"
    assert captured["headers"]["Idempotency-Key"] == msg.id


def test_signed_in_customer_can_request_return_once_and_only_for_delivered_order(full, monkeypatch):
    import datetime
    from app.api.store import router
    from app.db.store_models import StoreOrder, StoreOrderEvent, StoreReturnRequest
    from app.services.store_seed import DEMO_PASSWORD

    test_app = FastAPI()
    test_app.state.limiter = limiter
    test_app.include_router(router, prefix="/api/store")
    client = TestClient(test_app)
    token = client.post("/api/store/auth/login", json={
        "email": "emma.richardson@gmail.com", "password": DEMO_PASSWORD,
    }).json()["token"]
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": f"return-{uuid.uuid4().hex}"}
    order = full.query(StoreOrder).filter_by(email="emma.richardson@gmail.com").first()
    order.status = "delivered"
    order.updated_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    full.add(StoreOrderEvent(order_id=order.order_id, status="delivered", label="Delivered", occurred_at=order.updated_at))
    full.commit()

    response = client.post(f"/api/store/orders/{order.order_id}/returns", headers=headers, json={"reason": "Wrong size"})
    retry = client.post(f"/api/store/orders/{order.order_id}/returns", headers=headers, json={"reason": "Wrong size"})
    assert response.status_code == 201 and retry.json()["return_id"] == response.json()["return_id"]
    assert response.json()["status"] == "pending"
    assert full.query(StoreReturnRequest).filter_by(order_id=order.order_id).count() == 1
    conflict = client.post(f"/api/store/orders/{order.order_id}/returns", headers={**headers, "Idempotency-Key": f"return-{uuid.uuid4().hex}"}, json={"reason": "Another reason"})
    assert conflict.status_code == 409


def test_customer_tags_and_notes_persist_in_database():
    from app.auth.security import create_access_token, hash_password
    from app.db.models import Agent, SystemSetting
    from app.main import app

    db = SessionLocal()
    uname = f"tagmgr_{uuid.uuid4().hex[:8]}"
    em = f"persisted_{uuid.uuid4().hex[:8]}@example.com"
    ag = Agent(username=uname, full_name="Tag Manager", employee_id=f"TM-{uuid.uuid4().hex[:6]}", password_hash=hash_password("x"), role="manager")
    db.add(ag)
    db.commit()
    token = create_access_token(uname, ag.token_version)
    headers = {"Authorization": f"Bearer {token}", "X-Wrennon-Client": "agent-dashboard"}
    client = TestClient(app)
    try:
        r_tag = client.patch("/api/agent/customers/tags", headers=headers, json={"email": em, "tags": ["VIP", "Repeat"]})
        assert r_tag.status_code == 200 and r_tag.json()["tags"] == ["VIP", "Repeat"]

        r_note = client.post("/api/agent/customers/notes", headers=headers, json={"email": em, "text": "Prefers WhatsApp updates"})
        assert r_note.status_code == 200
        note_id = r_note.json()["note"]["id"]

        r_notes = client.get("/api/agent/customers/notes", params={"email": em}, headers=headers)
        assert r_notes.status_code == 200 and len(r_notes.json()["notes"]) == 1

        r_prof = client.get("/api/agent/customers/profile", params={"email": em}, headers=headers)
        assert r_prof.status_code == 200
        assert r_prof.json()["tags"] == ["VIP", "Repeat"]
        assert r_prof.json()["notes"][0]["text"] == "Prefers WhatsApp updates"

        r_del = client.request("DELETE", "/api/agent/customers/notes", headers=headers, json={"email": em, "id": note_id})
        assert r_del.status_code == 200 and r_del.json()["notes"] == []
    finally:
        db.query(SystemSetting).filter(SystemSetting.key.in_([f"cust_tags:{em}", f"cust_notes:{em}"])).delete(synchronize_session=False)
        db.query(Agent).filter_by(username=uname).delete()
        db.commit()
        db.close()


def test_single_merchant_handoff_activates_without_zendesk_ticket():
    from app.realtime.websocket_routes import _sync_phase3

    sid = f"handoff-{uuid.uuid4().hex}"
    with SessionLocal() as db:
        conv = Conversation(session_id=sid, customer_email="buyer@example.com")
        db.add(conv)
        db.commit()
        conv_id = conv.id

    try:
        res = _sync_phase3(
            sid,
            "I'm connecting you with a human teammate.",
            {
                "handoff_requested": True,
                "conversation_mode": "pending_human",
                "handoff_ticket_id": None,
                "handoff_summary": "Customer asked for manual refund approval.",
            },
            1,
            {"value": 1},
        )
        assert res is not None
        assert any(ev["type"] == "handoff" and ev["ticket_id"] is None for ev in res["events"])
        with SessionLocal() as verify:
            updated = verify.query(Conversation).filter_by(id=conv_id).one()
            assert updated.handoff_active is True
            assert updated.handoff_ticket_id is None
    finally:
        with SessionLocal() as db:
            db.query(Message).filter_by(conversation_id=conv_id).delete()
            db.query(Conversation).filter_by(id=conv_id).delete()
            db.commit()


def test_change_address_recovers_street_masked_by_pii(full):
    import asyncio
    from langchain_core.messages import HumanMessage
    from app.graph.nodes.tool_executor import tool_executor_node
    from app.graph.state import initial_state
    from app.services import store_service as svc

    order = svc.create_order(
        full, email="emma.richardson@gmail.com", name="Emma",
        address="1 Test St", city="Testville, TS", zip_code="00000",
        items=[{"product_id": "WRN-ACC-501", "size": "One size", "quantity": 1}],
    )
    full.commit()

    st = initial_state(customer_email="emma.richardson@gmail.com", session_id="addr-test")
    st["messages"] = [HumanMessage(content=f"Change the delivery address of order #{order.order_id} to 77 Elm Ave, Seattle WA 98103")]
    st["planned_tools"] = [{
        "name": "change_order_address",
        "args": {"order_id": order.order_id, "address": "[ADDRESS HIDDEN]", "city": "Seattle, WA", "zip": "98103", "confirmed": False},
    }]
    preview = asyncio.run(tool_executor_node(st))
    assert "NOT changed yet" in preview["gathered_context"][0]
    assert "77 Elm Ave" in preview["gathered_context"][0]

    st["planned_tools"] = [{
        "name": "change_order_address",
        "args": {"order_id": order.order_id, "address": "[ADDRESS HIDDEN]", "city": "Seattle, WA", "zip": "98103", "confirmed": True},
    }]
    done = asyncio.run(tool_executor_node(st))
    assert "will now be delivered to 77 Elm Ave" in done["gathered_context"][-1]
    full.expire_all()
    assert svc.get_order(full, order.order_id).ship_address == "77 Elm Ave"


def test_agent_dp_upload_checks_magic_bytes_and_serves_from_upload_dir(tmp_path, monkeypatch):
    import io
    from app.auth.security import create_access_token, hash_password
    from app.db.models import Agent
    from app.main import app
    from app.services import uploads

    monkeypatch.setattr(uploads, "UPLOAD_DIR", str(tmp_path))
    db = SessionLocal()
    uname = f"dpmgr_{uuid.uuid4().hex[:8]}"
    ag = Agent(username=uname, full_name="DP Mgr", employee_id=f"DP-{uuid.uuid4().hex[:6]}", password_hash=hash_password("x"), role="manager")
    db.add(ag)
    db.commit()
    headers = {"Authorization": f"Bearer {create_access_token(uname, ag.token_version)}", "X-Wrennon-Client": "agent-dashboard"}
    client = TestClient(app)
    try:
        bad = client.post("/api/admin/upload-dp", headers=headers, files={"file": ("evil.png", io.BytesIO(b"<html>bad</html>"), "image/png")})
        assert bad.status_code == 415

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        good = client.post("/api/admin/upload-dp", headers=headers, files={"file": ("avatar.png", io.BytesIO(png), "image/png")})
        assert good.status_code == 200
        dp_url = good.json()["dp_url"]
        assert dp_url.startswith("/agent/images/uploads/")
        assert (tmp_path / "agent_dps" / dp_url.rsplit("/", 1)[-1]).is_file()
        served = client.get(dp_url)
        assert served.status_code == 200 and served.content == png
    finally:
        db.query(Agent).filter_by(username=uname).delete()
        db.commit()
        db.close()


def test_single_merchant_consolidation_handles_missing_default_when_wrennon_exists(tmp_path, monkeypatch):
    import sqlite3
    from alembic import command
    from alembic.config import Config

    legacy_db = tmp_path / "legacy_wrennon.db"
    url = f"sqlite:///{legacy_db}"
    monkeypatch.setenv("TEST_DATABASE_URL", url)
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "b8c3f2a6d1e9")

    conn = sqlite3.connect(legacy_db)
    conn.execute("DELETE FROM tenants WHERE id = 'default'")
    conn.execute(
        "INSERT INTO tenants (id, slug, name, public_key, shopify_store_url, is_active) "
        "VALUES ('wrennon', 'wrennon', 'Wrennon', 'wt_wrennon_live', 'wrennon.myshopify.com', 1)"
    )
    conn.execute(
        "INSERT INTO tenants (id, slug, name, public_key, is_active) "
        "VALUES ('northbound-goods', 'northbound-goods', 'Northbound Goods', 'wt_nb_live', 1)"
    )
    conn.execute(
        "INSERT INTO agents (tenant_id, id, username, password_hash, role, totp_enabled, token_version, created_at) "
        "VALUES ('wrennon', 'ag-1', 'wrennon_owner', 'hash', 'admin', 0, 1, '2026-01-01 00:00:00')"
    )
    conn.commit()
    conn.close()

    command.upgrade(cfg, "head")

    conn = sqlite3.connect(legacy_db)
    tenants = dict(conn.execute("SELECT id, is_active FROM tenants").fetchall())
    assert tenants["default"] == 1
    assert tenants["wrennon"] == 0
    assert tenants["northbound-goods"] == 0
    assert conn.execute("SELECT tenant_id FROM agents WHERE id='ag-1'").fetchone()[0] == "default"
    conn.close()
