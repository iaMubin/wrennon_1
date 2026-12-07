"""Authenticated HTTP ecommerce connector for decoupled external storefronts.

Communicates with a standalone storefront service using HMAC-SHA256 request
signatures (X-Store-Timestamp + X-Store-Signature) and enforces SSRF validation
against private/metadata IPs in production.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlparse

import httpx

from app.config import settings
from app.core.tracing import outbound_trace_headers
from app.logger import logger
from .base import EcommerceProvider


def _sign_headers(secret: str, method: str, path_and_query: str, body: bytes = b"") -> dict[str, str]:
    ts = str(int(time.time()))
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{ts}.{method.upper()}.{path_and_query}.{body_hash}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {"X-Store-Timestamp": ts, "X-Store-Signature": sig}


def _check_public_ip_literal(raw_host: str) -> None:
    try:
        addr = ipaddress.ip_address(raw_host)
    except ValueError:
        return
    if not addr.is_global:
        raise ValueError(f"Non-public IP address rejected for external URL: {raw_host}")


def validate_store_api_url(raw_url: str, *, allow_private: Optional[bool] = None) -> str:
    val = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must start with http:// or https:// and include a valid hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not embed credentials")

    host = parsed.hostname.strip().lower()
    allow_priv = settings.private_store_urls_allowed if allow_private is None else allow_private
    if not allow_priv:
        if parsed.scheme != "https":
            raise ValueError("External URL must use HTTPS in production")
        if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Private/local hostnames are not allowed in production")
        _check_public_ip_literal(host)
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            for _fam, _type, _proto, _canon, sockaddr in infos:
                ip_str = sockaddr[0].split("%")[0]
                addr = ipaddress.ip_address(ip_str)
                if not addr.is_global:
                    raise ValueError(f"Resolved non-public IP address ({ip_str}) rejected for URL")
        except socket.gaierror:
            pass
    return val


class ExternalStoreProvider(EcommerceProvider):
    """HTTP client adapter implementing EcommerceProvider against /connector/*."""

    requires_verification = True

    def __init__(
        self,
        base_url: str,
        shared_secret: str,
        public_store_url: Optional[str] = None,
        client: Optional[httpx.Client] = None,
    ):
        clean_base = validate_store_api_url(base_url)
        if not shared_secret:
            raise ValueError("shared_secret is required for ExternalStoreProvider")
        self.base_url = clean_base
        self.public_store_url = (public_store_url or clean_base).rstrip("/")
        self._secret = shared_secret
        self._client = client or httpx.Client(timeout=8.0)

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> Optional[Any]:
        import json as _json

        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        path_and_query = f"{path}?{query}" if query else path
        body_bytes = _json.dumps(json_body, separators=(",", ":")).encode("utf-8") if json_body is not None else b""
        headers = {**outbound_trace_headers(), **_sign_headers(self._secret, method, path_and_query, body_bytes)}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            resp = self._client.request(
                method.upper(),
                f"{self.base_url}{path_and_query}",
                headers=headers,
                content=body_bytes if json_body is not None else None,
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("ExternalStoreProvider request failed (%s %s): %s: %s", method, path, type(e).__name__, e)
            return None

    def get_order_status(
        self,
        order_id: str,
        verify_email: Optional[str] = None,
        include_email: bool = False,
    ) -> Optional[Dict[str, Any]]:
        clean = str(order_id or "").strip().lstrip("#")
        if not clean:
            return None
        params = {"email": verify_email.strip().lower()} if verify_email else None
        data = self._request("GET", f"/connector/orders/{clean}", params=params)
        if isinstance(data, dict) and not include_email:
            data = {k: v for k, v in data.items() if k != "email"}
        return data if isinstance(data, dict) else None

    def get_order_by_email(self, email: str, include_email: bool = False) -> Optional[Dict[str, Any]]:
        if not email or not email.strip():
            return None
        data = self._request("GET", "/connector/orders/by-email", params={"email": email.strip().lower()})
        if isinstance(data, dict) and not include_email:
            data = {k: v for k, v in data.items() if k != "email"}
        return data if isinstance(data, dict) else None

    def get_customer_info(
        self,
        email: Optional[str] = None,
        phone: Optional[str] = None,
        customer_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        params: dict[str, str] = {}
        if email:
            params["email"] = email.strip().lower()
        if phone:
            params["phone"] = phone.strip()
        if customer_id:
            params["customer_id"] = str(customer_id).strip()
        if not params:
            return None
        data = self._request("GET", "/connector/customers", params=params)
        return data if isinstance(data, dict) else None

    def recommend_product(self, context_keywords: str) -> List[Dict[str, Any]]:
        data = self._request("GET", "/connector/products/recommend", params={"q": context_keywords or ""})
        if isinstance(data, dict) and isinstance(data.get("products"), list):
            products = []
            for p in data["products"]:
                item = dict(p)
                link = item.get("link") or ""
                if link.startswith("/"):
                    item["link"] = f"{self.public_store_url}{link}"
                products.append(item)
            return products
        return []

    def process_refund(self, order_id: str, amount: float) -> Dict[str, Any]:
        data = self._request("POST", "/connector/refunds", json_body={"order_id": str(order_id), "amount": float(amount)})
        if isinstance(data, dict):
            return data
        return {"order_id": str(order_id), "status": "failed", "error": "External store refund request failed."}

    def update_subscription(self, customer_email: str, action: str) -> Dict[str, Any]:
        return {"email": customer_email, "subscription_status": "unsupported", "error": "External store does not support subscriptions."}

    def track_purchase(self, product_id: str) -> Dict[str, Any]:
        return {"success": True, "product_id": product_id}
