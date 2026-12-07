"""Comprehensive test suite for all single-merchant enterprise features ported into wrennon_1."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
from pathlib import Path
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pytest

from app.auth.security import hash_password
from app.config import settings
from app.db.models import Agent, Conversation
from app.db.session import SessionLocal
from app.db.tenancy import current_tenant
from app.main import app
from app.realtime.connection_manager import manager
from app.services.circuit_breaker import CircuitBreaker, reset_all_breakers
from app.services.integrations import invalidate_provider_cache
from app.services.integrations.external_store import ExternalStoreProvider, validate_store_api_url
from app.services.integrations.shopify import ShopifyProvider
from app.services.ops_backup_monitor import get_monitoring_snapshot_sync, run_automated_backup_sync, run_uptime_probe
from app.services.storage import LocalDiskStorage, S3ObjectStorage
from app.services.turn_telemetry import TurnTelemetryCollector, persist_turn_trace_sync
from app.services.webhooks import deliver_webhook_delivery, emit_webhook_event, sign_webhook_payload

client = TestClient(app)


def _ensure_users() -> tuple[str, str]:
    mgr_name = "ent_mgr"
    ag_name = "ent_agent"
    with SessionLocal() as db:
        for uname, role in ((mgr_name, "manager"), (ag_name, "agent")):
            existing = db.query(Agent).filter_by(username=uname).first()
            if not existing:
                db.add(
                    Agent(
                        username=uname,
                        full_name=f"Test {role.title()}",
                        employee_id=f"ENT-{uname[-3:].upper()}",
                        role=role,
                        password_hash=hash_password("SecureTest!123"),
                    )
                )
        db.commit()
    return mgr_name, ag_name


def _auth_headers(username: str) -> dict[str, str]:
    res = client.post("/api/agent/login", data={"username": username, "password": "SecureTest!123"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture(autouse=True)
def _reset_tenant_ctx():
    tok = current_tenant.set(None)
    try:
        yield
    finally:
        current_tenant.reset(tok)


@pytest.fixture()
def fernet_key(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "tenant_secrets_key", key)
    return key


def test_crm_suite_b2b_custom_fields_deals_tasks_attribution_and_mentions(db):
    mgr, ag = _ensure_users()
    hdrs = _auth_headers(mgr)
    ag_hdrs = _auth_headers(ag)

    # 1. B2B Company CRUD
    comp_res = client.post(
        "/api/crm/companies",
        headers=hdrs,
        json={"name": "Acme Corp", "domain": f"acme-{uuid.uuid4().hex[:6]}.example", "tier": "enterprise", "arr": 48000},
    )
    assert comp_res.status_code == 200, comp_res.text
    comp_id = comp_res.json()["id"]
    assert client.get("/api/crm/companies", headers=hdrs).status_code == 200

    # 2. Custom field definition
    cf_key = f"tier_{uuid.uuid4().hex[:6]}"
    cf_res = client.post(
        "/api/crm/custom-fields",
        headers=hdrs,
        json={"entity_type": "contact", "field_key": cf_key, "label": "VIP Tier", "field_type": "text"},
    )
    assert cf_res.status_code == 200, cf_res.text
    assert cf_res.json()["field_key"] == cf_key

    # 3. Unified Contact + Channel Identity + Timeline
    email = f"buyer-{uuid.uuid4().hex[:6]}@example.com"
    c_res = client.post(
        "/api/crm/contacts",
        headers=hdrs,
        json={
            "full_name": "Ada Buyer",
            "email": email,
            "phone": "+15551230001",
            "company_id": comp_id,
            "tags": ["vip"],
            "identity_channel": "whatsapp",
            "identity_external_id": f"wa-{uuid.uuid4().hex[:6]}",
        },
    )
    assert c_res.status_code == 200, c_res.text
    contact_id = c_res.json()["id"]

    # Create recent web conversation so 72h order attribution links cleanly
    sess_id = f"attr-{uuid.uuid4().hex[:10]}"
    conv = Conversation(session_id=sess_id, customer_email=email, contact_id=contact_id, channel="web")
    db.add(conv)
    db.commit()

    # 4. Deal & Task CRUD
    deal_res = client.post(
        "/api/crm/deals",
        headers=hdrs,
        json={"title": "VIP Replacement", "contact_id": contact_id, "stage": "proposal", "amount": 250.0},
    )
    assert deal_res.status_code == 200, deal_res.text
    deal_id = deal_res.json()["id"]
    patch_deal = client.patch(f"/api/crm/deals/{deal_id}", headers=hdrs, json={"stage": "won"})
    assert patch_deal.status_code == 200 and patch_deal.json()["stage"] == "won"

    task_res = client.post("/api/crm/tasks", headers=hdrs, json={"title": "Confirm VIP tracking", "contact_id": contact_id, "priority": "high"})
    assert task_res.status_code == 200
    task_id = task_res.json()["id"]
    assert client.patch(f"/api/crm/tasks/{task_id}", headers=hdrs, json={"status": "done"}).json()["status"] == "done"

    # 5. Checkout 72h attribution
    attr_res = client.post(
        "/api/crm/attribution/order-event",
        headers=hdrs,
        json={"external_order_id": f"ORD-{uuid.uuid4().hex[:6]}", "amount": 180.0, "email": email},
    )
    assert attr_res.status_code == 200, attr_res.text
    attr_body = attr_res.json()
    assert attr_body["attributed"] is True
    assert attr_body["conversation_session_id"] == sess_id

    tl_res = client.get(f"/api/crm/contacts/{contact_id}/timeline", headers=hdrs)
    assert tl_res.status_code == 200
    assert float(tl_res.json()["contact"]["lifetime_value"]) >= 180.0

    # 6. Agent Mention notification extraction + read mark
    from app.realtime.websocket_routes import _sync_agent_reply

    note_res = _sync_agent_reply(sess_id, mgr, f"Hey @{ag} please inspect this refund.", is_internal=True)
    assert note_res is not None and ag in note_res["mentions"]
    mentions = client.get("/api/crm/mentions?unread_only=true", headers=ag_hdrs).json()["items"]
    assert any(m["conversation_session_id"] == sess_id for m in mentions)
    m_id = next(m["id"] for m in mentions if m["conversation_session_id"] == sess_id)
    assert client.post(f"/api/crm/mentions/{m_id}/read", headers=ag_hdrs).json()["is_read"] is True


def test_agent_store_actions_and_external_store_connector(db, monkeypatch):
    mgr, _ = _ensure_users()
    hdrs = _auth_headers(mgr)

    # Local StoreDB 1-click discount, cancel & refund
    monkeypatch.setenv("ECOMMERCE_PROVIDER", "store_db")
    invalidate_provider_cache()
    try:
        from app.db.store_models import StoreOrder

        proc_order = db.query(StoreOrder).filter(StoreOrder.status.in_(["processing", "placed"])).first()
        paid_order = db.query(StoreOrder).filter(StoreOrder.status == "delivered").first()
        assert proc_order is not None and paid_order is not None
        disc = client.post(
            "/api/crm/store-actions/order-action",
            headers=hdrs,
            json={"order_id": proc_order.order_id, "action": "discount", "percent_off": 15.0},
        )
        assert disc.status_code == 200 and disc.json()["ok"] is True

        ref = client.post(
            "/api/crm/store-actions/order-action",
            headers=hdrs,
            json={"order_id": paid_order.order_id, "action": "refund", "amount": 5.0, "reason": "damaged"},
        )
        assert ref.status_code == 200 and ref.json()["ok"] is True and ref.json()["amount"] == 5.0

        can = client.post(
            "/api/crm/store-actions/order-action",
            headers=hdrs,
            json={"order_id": proc_order.order_id, "action": "cancel"},
        )
        assert can.status_code == 200 and can.json()["ok"] is True
    finally:
        monkeypatch.setenv("ECOMMERCE_PROVIDER", "")
        invalidate_provider_cache()

    # SSRF validation on ExternalStoreProvider / webhooks when private URLs disallowed
    with pytest.raises(ValueError):
        validate_store_api_url("http://169.254.169.254/latest/meta-data", allow_private=False)
    with pytest.raises(ValueError):
        validate_store_api_url("http://localhost:9000/api", allow_private=False)
    assert validate_store_api_url("https://shop.example.com/", allow_private=True) == "https://shop.example.com"

    # ExternalStoreProvider HMAC request signing
    captured = {}

    class _FakeResp:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"order_id": "EXT-1", "status": "shipped", "total_amount": 49.0}

    fake_client = MagicMock()
    def _req(method, url, headers=None, content=None):
        captured["headers"] = headers
        return _FakeResp()
    fake_client.request.side_effect = _req

    prov = ExternalStoreProvider("https://shop.example.com", "super-secret-key", client=fake_client)
    out = prov.get_order_status("EXT-1")
    assert out["status"] == "shipped"
    assert "X-Store-Signature" in captured["headers"] and "X-Store-Timestamp" in captured["headers"]

    # ShopifyProvider GraphQL 1-click actions (cancel / refund / discount)
    sp = ShopifyProvider("demo.myshopify.com", "shpat_test_123")
    with patch.object(sp, "_graphql") as mock_gql:
        mock_gql.return_value = {
            "orders": {"nodes": [{"id": "gid://shopify/Order/1001", "name": "#1001"}]},
            "orderCancel": {"job": {"id": "gid://shopify/Job/1", "done": True}, "userErrors": []},
            "refundCreate": {"refund": {"id": "gid://shopify/Refund/1", "createdAt": "2026-01-01T00:00:00Z"}, "userErrors": []},
            "discountCodeBasicCreate": {"codeDiscountNode": {"id": "gid://shopify/DiscountCodeNode/1"}, "userErrors": []},
        }
        assert sp.agent_cancel_order("1001")["ok"] is True
        assert sp.agent_refund_order("1001", 25.0)["ok"] is True
        assert sp.agent_create_discount_code("SAVE10", 10.0)["ok"] is True


def test_kb_upload_background_ingestion_and_delete(tmp_path, monkeypatch):
    mgr, _ = _ensure_users()
    hdrs = _auth_headers(mgr)
    monkeypatch.setattr(settings, "pinecone_api_key", "YOUR_NEW_PINECONE_API_KEY")
    monkeypatch.setattr(settings, "storage_backend", "local")
    monkeypatch.setattr("app.services.uploads.UPLOAD_DIR", tmp_path)

    # Reject invalid extension
    bad = client.post(
        "/api/admin/kb/upload",
        headers=hdrs,
        data={"title": "Invalid"},
        files={"file": ("evil.exe", b"MZ...", "application/octet-stream")},
    )
    assert bad.status_code == 400

    # Valid Markdown doc -> queued -> BackgroundTasks executes process_job_now -> indexed
    up = client.post(
        "/api/admin/kb/upload",
        headers=hdrs,
        data={"title": "Shipping Policy 2026"},
        files={"file": ("shipping.md", b"# Shipping\nFree shipping over $50 across North America.", "text/markdown")},
    )
    assert up.status_code == 202, up.text
    doc_id = up.json()["doc_id"]

    docs = client.get("/api/admin/kb", headers=hdrs).json()
    row = next(d for d in docs if d["doc_id"] == doc_id)
    assert row["status"] == "indexed" and row["chunk_count"] >= 1

    dlt = client.delete(f"/api/admin/kb/{doc_id}", headers=hdrs)
    assert dlt.status_code == 200 and dlt.json()["deleted"] == doc_id


def test_help_center_cms_and_customer_portal(db, monkeypatch):
    mgr, _ = _ensure_users()
    hdrs = _auth_headers(mgr)

    # Help Center CMS CRUD + public views & helpful votes
    art_res = client.post(
        "/api/admin/help-articles",
        headers=hdrs,
        json={"title": "How to Track Returns", "category": "Returns", "body_md": "Visit the portal to start a return."},
    )
    assert art_res.status_code == 200, art_res.text
    art_id = art_res.json()["id"]
    slug = art_res.json()["slug"]

    pub_list = client.get("/api/public/help/articles?q=Returns")
    assert pub_list.status_code == 200 and any(a["slug"] == slug for a in pub_list.json()["items"])

    detail = client.get(f"/api/public/help/articles/{slug}")
    assert detail.status_code == 200 and detail.json()["view_count"] >= 1

    helpful = client.post(f"/api/public/help/articles/{slug}/helpful")
    assert helpful.status_code == 200 and helpful.json()["helpful_count"] >= 1

    # Customer Self-Service Ticket Portal
    email = f"portal-{uuid.uuid4().hex[:6]}@example.com"
    reg = client.post(
        "/api/store/auth/register",
        json={"email": email, "password": "PortalPassword!123", "name": "Portal User"},
    )
    assert reg.status_code in (200, 201), reg.text
    cust_tok = reg.json()["token"]
    cust_hdrs = {"Authorization": f"Bearer {cust_tok}"}

    sid = f"portal-{uuid.uuid4().hex[:8]}"
    other_sid = f"portal-other-{uuid.uuid4().hex[:8]}"
    conv = Conversation(session_id=sid, customer_email=email, resolved=True)
    other = Conversation(session_id=other_sid, customer_email="someone_else@example.com")
    db.add_all([conv, other])
    db.commit()

    # Unauthenticated fails closed
    assert client.get("/api/portal/tickets").status_code == 401
    # Customer lists own tickets only
    tickets = client.get("/api/portal/tickets", headers=cust_hdrs).json()["items"]
    assert any(t["session_id"] == sid for t in tickets)
    assert all(t["session_id"] != other_sid for t in tickets)
    assert client.get(f"/api/portal/tickets/{other_sid}", headers=cust_hdrs).status_code == 404

    # Customer replies (reopens resolved ticket) & submits CSAT
    rep = client.post(f"/api/portal/tickets/{sid}/reply", headers=cust_hdrs, json={"content": "Quick follow-up question"})
    assert rep.status_code == 200
    csat = client.post(f"/api/portal/tickets/{sid}/csat", headers=cust_hdrs, json={"rating": 5, "comment": "Great"})
    assert csat.status_code == 200 and csat.json()["rating"] == 5

    # Clean up test help article
    assert client.delete(f"/api/admin/help-articles/{art_id}", headers=hdrs).status_code == 200


def test_omnichannel_routing_sla_workflows_webhooks_and_custom_tools(db, fernet_key, monkeypatch):
    mgr, ag = _ensure_users()
    hdrs = _auth_headers(mgr)
    monkeypatch.setattr(manager, "broadcast_to_agents", AsyncMock(return_value=None))

    # 1. Team + member routing
    t_res = client.post(
        "/api/teams",
        headers=hdrs,
        json={"name": f"OpsTeam-{uuid.uuid4().hex[:4]}", "routing_strategy": "round_robin", "max_concurrent_per_agent": 10, "sla_minutes_override": 30},
    )
    assert t_res.status_code == 200
    team_id = t_res.json()["id"]
    assert client.post(f"/api/teams/{team_id}/members", headers=hdrs, json={"agent_username": ag}).status_code == 200

    # 2. Signed channel account & omnichannel webhook ingest
    secret = "omni-hmac-secret-123"
    ch_res = client.post(
        "/api/channels/accounts",
        headers=hdrs,
        json={
            "channel": "sms",
            "name": "Support SMS",
            "address_or_id": f"+1555{uuid.uuid4().hex[:6]}",
            "webhook_secret": secret,
            "config": {"default_team_id": team_id, "auto_ai_reply": False},
        },
    )
    assert ch_res.status_code == 200, ch_res.text
    acc_id = ch_res.json()["id"]

    body = json.dumps({"From": "+15559990001", "Body": "Where is my order?", "MessageSid": f"sm-{uuid.uuid4().hex[:8]}"}).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert client.post(f"/api/channels/ingest/sms/{acc_id}", content=body, headers={"Content-Type": "application/json", "X-Wrennon-Channel-Signature": "bad"}).status_code == 401
    ing = client.post(f"/api/channels/ingest/sms/{acc_id}", content=body, headers={"Content-Type": "application/json", "X-Wrennon-Channel-Signature": f"sha256={sig}"})
    assert ing.status_code == 200, ing.text
    ing_sid = ing.json()["results"][0]["session_id"]

    # Check team auto-routing & SLA deadline + SLA breach sweep
    conv = db.query(Conversation).filter_by(session_id=ing_sid).one()
    assert conv.assigned_agent == ag
    conv.sla_due_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(minutes=5)
    conv.priority = "normal"
    db.commit()
    sweep = client.post("/api/teams/sla/sweep", headers=hdrs)
    assert sweep.status_code == 200 and sweep.json()["breached_count"] >= 1

    # 3. Declarative Workflow Rules + Dry Run
    rule_res = client.post(
        "/api/workflows/rules",
        headers=hdrs,
        json={
            "name": "Urgent Refund Rule",
            "trigger_event": "message.inbound",
            "conditions": [{"field": "channel", "op": "eq", "value": "whatsapp"}],
            "actions": [{"type": "set_priority", "priority": "urgent"}],
        },
    )
    assert rule_res.status_code == 200
    rule_id = rule_res.json()["id"]
    dry = client.post("/api/workflows/rules/test", headers=hdrs, json={"trigger_event": "message.inbound", "context": {"channel": "whatsapp"}})
    assert dry.status_code == 200 and dry.json()["matched_count"] >= 1
    assert client.delete(f"/api/workflows/rules/{rule_id}", headers=hdrs).status_code == 200

    # 4. Webhooks + SSRF block + HMAC signing + retry
    monkeypatch.setattr(settings, "allow_private_store_urls", False)
    assert client.post(
        "/api/webhooks/endpoints",
        headers=hdrs,
        json={"name": "SSRF Target", "url": "http://127.0.0.1:9000/hook", "events": ["*"]},
    ).status_code == 400
    monkeypatch.setattr(settings, "allow_private_store_urls", True)
    ep_res = client.post(
        "/api/webhooks/endpoints",
        headers=hdrs,
        json={"name": "ERP Webhook", "url": "https://erp.example.com/hook", "events": ["conversation.resolved"]},
    )
    assert ep_res.status_code == 200 and ep_res.json()["signing_secret"]
    ep_id = ep_res.json()["id"]
    sig_val = sign_webhook_payload("sec", b'{"a":1}')
    assert sig_val.startswith("sha256=")

    with SessionLocal() as s:
        d_ids = emit_webhook_event(s, "default", "conversation.resolved", {"session_id": ing_sid})
        s.commit()
    assert len(d_ids) >= 1

    class _OkResp:
        status_code = 200
        text = "ok"
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=_OkResp())
    assert asyncio.run(deliver_webhook_delivery(d_ids[0], "default", http_client=fake_client)) == "delivered"
    assert client.delete(f"/api/webhooks/endpoints/{ep_id}", headers=hdrs).status_code == 200

    # 5. No-Code AiCustomTool + Voice Webhook + Translation
    tool_name = f"check_loyalty_{uuid.uuid4().hex[:5]}"
    tool_res = client.post(
        "/api/workflows/ai-tools",
        headers=hdrs,
        json={
            "name": tool_name,
            "description": "Lookup customer loyalty balance",
            "endpoint_url": "https://loyalty.example.com/balance",
            "http_method": "POST",
            "requires_confirmation": True,
        },
    )
    assert tool_res.status_code == 200, tool_res.text
    tool_id = tool_res.json()["id"]

    from app.services.ai_custom_tools import execute_custom_ai_tool

    found, gate_msg, req_conf = asyncio.run(execute_custom_ai_tool("default", tool_name, {"email": "a@example.com"}))
    assert found is True and req_conf is True and "NOT executed yet" in gate_msg

    cli = MagicMock()
    r_obj = MagicMock(status_code=200, text='{"points":500}')
    cli.request = AsyncMock(return_value=r_obj)
    found2, out2, _ = asyncio.run(
        execute_custom_ai_tool("default", tool_name, {"email": "a@example.com", "confirmed": True}, http_client=cli)
    )
    assert found2 is True and json.loads(out2)["points"] == 500
    assert client.delete(f"/api/workflows/ai-tools/{tool_id}", headers=hdrs).status_code == 200

    # Voice webhook
    v_body = json.dumps({"From": "+15552223333", "CallStatus": "completed", "CallDuration": 42, "TranscriptionText": "Need return label"}).encode()
    v_sig = hmac.new(secret.encode(), v_body, hashlib.sha256).hexdigest()
    v_res = client.post(f"/api/channels/voice/webhook/{acc_id}", content=v_body, headers={"Content-Type": "application/json", "X-Wrennon-Channel-Signature": f"sha256={v_sig}"})
    assert v_res.status_code == 200 and v_res.json()["status"] == "completed"
    calls = client.get("/api/crm/calls", headers=hdrs).json()["items"]
    assert any(c["from_number"] == "+15552223333" for c in calls)

    # Live translation
    with patch("app.services.translation._safe_llm_call", new=AsyncMock(return_value="Where is my package?")):
        tr = client.post("/api/channels/translate", headers=hdrs, json={"text": "Donde esta mi paquete?", "target_language": "English"})
        assert tr.status_code == 200 and tr.json()["translated_text"] == "Where is my package?"

    assert client.delete(f"/api/channels/accounts/{acc_id}", headers=hdrs).status_code == 200


def test_evals_ai_telemetry_circuit_breaker_metrics_tracing_storage_and_backups(tmp_path, monkeypatch):
    mgr, _ = _ensure_users()
    hdrs = _auth_headers(mgr)

    # 1. Eval Studio
    scen = client.get("/api/admin/evals/scenarios", headers=hdrs)
    assert scen.status_code == 200 and len(scen.json()["scenarios"]) >= 1
    eval_res = client.post("/api/admin/evals/run", headers=hdrs, json={"mode": "fast"})
    assert eval_res.status_code == 200
    ev = eval_res.json()
    assert ev["passed"] == ev["total"] and ev["failed"] == 0

    # 2. Per-turn AI telemetry + /api/analytics/ai-telemetry
    sid = f"tele-{uuid.uuid4().hex[:8]}"
    with SessionLocal() as s:
        s.add(Conversation(session_id=sid, channel="web"))
        s.commit()
    coll = TurnTelemetryCollector(tenant_id="default", session_id=sid, channel="web", actor_type="ai_turn")
    coll.add_usage(400, 120, model="openai/gpt-oss-120b")
    coll.add_manager_ms(120.5)
    coll.add_tools_ms(45.2, ["get_order_status"])
    trace_id = persist_turn_trace_sync(coll, total_ms=210.0, outcome="ok")
    assert trace_id is not None

    tele = client.get("/api/analytics/ai-telemetry?hours=24", headers=hdrs)
    assert tele.status_code == 200 and tele.json()["summary"]["total_turns"] >= 1
    conv_tele = client.get(f"/api/analytics/conversations/{sid}/telemetry", headers=hdrs)
    assert conv_tele.status_code == 200 and len(conv_tele.json()["turns"]) >= 1

    # 3. CircuitBreaker state transitions
    reset_all_breakers()
    cb = CircuitBreaker("test_svc", failure_threshold=2, recovery_timeout=1.0)
    assert cb.allow_request() is True
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "open" and cb.allow_request() is False

    # 4. Prometheus /metrics + W3C traceparent
    m_res = client.get("/metrics", headers=hdrs)
    assert m_res.status_code == 200
    assert "wrennon_up 1" in m_res.text and "wrennon_circuit_breaker_state" in m_res.text
    assert "traceparent" in m_res.headers and "x-request-id" in m_res.headers

    # 5. Storage LocalDiskStorage & S3ObjectStorage XML parse / SigV4 headers
    local = LocalDiskStorage(lambda: tmp_path / "obj")
    local.put_bytes("docs/a.txt", b"hello-world", "text/plain")
    assert local.get_bytes("docs/a.txt") == b"hello-world"
    assert any(k == "docs/a.txt" for k, _sz, _mt in local.list_objects("docs/"))
    local.delete_object("docs/a.txt")
    assert local.get_bytes("docs/a.txt") is None

    s3 = S3ObjectStorage(
        endpoint_url=None,
        bucket="wrennon-test",
        region="us-east-1",
        access_key_id="AKIA_TEST",
        secret_access_key="SECRET_TEST",
    )
    signed, signed_url = s3._sign_headers("GET", "/wrennon-test/wrennon/docs/a.txt", [], b"")
    assert "authorization" in signed and signed["authorization"].startswith("AWS4-HMAC-SHA256")
    assert "wrennon-test" in signed_url
    xml_body = "<ListBucketResult><Contents><Key>wrennon/kb/1.pdf</Key><Size>128</Size></Contents></ListBucketResult>"
    fake_resp = MagicMock(status_code=200, text=xml_body, raise_for_status=lambda: None)
    with patch.object(s3._client, "get", return_value=fake_resp):
        listed = s3.list_objects("kb/")
        assert len(listed) == 1 and listed[0][0] == "kb/1.pdf" and listed[0][1] == 128

    # 6. Automated SQLite backup & uptime probe + admin ops endpoints
    bk_dir = str(tmp_path / "backups")
    hist_path = str(tmp_path / "uptime.jsonl")
    bk = run_automated_backup_sync(trigger="pytest", backup_dir=bk_dir, retention_days=7)
    assert bk["status"] == "ok" and Path(bk_dir, bk["db_file"]).exists()
    probe = asyncio.run(run_uptime_probe(trigger_alerts=False, history_path=hist_path))
    assert probe["status"] in ("operational", "degraded") and probe["database"] == "healthy"
    snap = get_monitoring_snapshot_sync(history_path=hist_path, backup_dir=bk_dir)
    assert snap["backups"]["count"] >= 1 and snap["uptime"]["total_checks"] >= 1

    assert client.get("/api/admin/ops/monitoring", headers=hdrs).status_code == 200
    assert client.post("/api/admin/ops/probe", headers=hdrs).status_code == 200
