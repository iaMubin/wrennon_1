import json

import httpx

from app.services.integrations.zendesk import ZendeskProvider


def test_create_ticket_calls_zendesk_and_keeps_note_private():
    captured = {}

    def handler(request: httpx.Request):
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.content)
        return httpx.Response(201, json={"ticket": {"id": 1234, "status": "open"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZendeskProvider("secret", "wrennon", "agent@example.com", client=client)
    result = provider.create_support_ticket("customer@example.com", "Order is delayed", "1001")

    assert result == {"ticket_id": "1234", "status": "open"}
    assert captured["url"].endswith("/api/v2/tickets.json")
    assert captured["payload"]["ticket"]["comment"] == {"body": "Order is delayed", "public": False}
    assert captured["payload"]["ticket"]["requester"]["email"] == "customer@example.com"
    assert "order 1001" in captured["payload"]["ticket"]["subject"]


def test_reopen_ticket_updates_real_ticket():
    captured = {}

    def handler(request: httpx.Request):
        captured["method"] = request.method
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"ticket": {"id": 45, "status": "open"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZendeskProvider("secret", "wrennon", "agent@example.com", client=client)
    result = provider.reopen_support_ticket("45", "Customer returned")

    assert result == {"ticket_id": "45", "status": "open"}
    assert captured["method"] == "PUT"
    assert captured["url"].endswith("/api/v2/tickets/45.json")


def test_unconfigured_provider_does_not_claim_a_fake_ticket():
    provider = ZendeskProvider("", "", "")
    assert provider.create_support_ticket("customer@example.com", "Help") == {
        "ticket_id": None,
        "status": "unconfigured",
    }
