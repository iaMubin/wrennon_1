import re
from typing import Optional, Dict, Any
import httpx
from .base import CRMProvider

class ZendeskProvider(CRMProvider):
    def __init__(self, api_token: str, subdomain: str, email: str, client: Optional[httpx.Client] = None):
        self.api_token = api_token or ""
        self.subdomain = re.sub(r"[^a-zA-Z0-9-]", "", subdomain or "")
        self.email = email or ""
        self.base_url = f"https://{self.subdomain}.zendesk.com/api/v2" if self.subdomain else ""
        self._client = client or httpx.Client(timeout=httpx.Timeout(8.0, connect=3.0))

    @property
    def configured(self) -> bool:
        return bool(self.api_token and self.subdomain and self.email)

    def _request(self, method: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.configured:
            return {"ticket_id": None, "status": "unconfigured"}
        response = self._client.request(
            method,
            f"{self.base_url}{path}",
            auth=(f"{self.email}/token", self.api_token),
            json=payload,
        )
        response.raise_for_status()
        body = response.json()
        ticket = body.get("ticket") or {}
        if not ticket.get("id"):
            raise ValueError("Zendesk returned no ticket id")
        return {"ticket_id": str(ticket["id"]), "status": ticket.get("status") or "open"}

    def create_support_ticket(self, customer_email: str, conversation_summary: str, order_id: Optional[str] = None) -> Dict[str, Any]:
        ticket = {
            "subject": f"Wrennon chat support{f' — order {order_id}' if order_id else ''}",
            "comment": {"body": (conversation_summary or "Customer requested human support.")[:60000], "public": False},
            "requester": {"email": customer_email},
            "priority": "normal",
            "tags": ["wrennon_chat"],
        }
        return self._request("POST", "/tickets.json", {"ticket": ticket})

    def reopen_support_ticket(self, ticket_id: str, conversation_summary: str) -> Dict[str, Any]:
        if not str(ticket_id).isdigit():
            raise ValueError("Zendesk ticket id must be numeric")
        ticket = {
            "status": "open",
            "comment": {"body": (conversation_summary or "Customer reopened the conversation.")[:60000], "public": False},
        }
        return self._request("PUT", f"/tickets/{ticket_id}.json", {"ticket": ticket})
