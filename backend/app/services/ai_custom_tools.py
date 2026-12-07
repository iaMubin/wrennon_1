"""No-Code Custom AI Procedures loader & SSRF-guarded executor."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from app.db.models import AiCustomTool
from app.db.session import SessionLocal
from app.db.tenancy import bind_session, current_tenant
from app.logger import logger
from app.security.secrets_box import SecretsUnavailable, decrypt
from app.services.webhooks import validate_webhook_url

_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH"}


def load_active_custom_tools_sync(tenant_id: str | None) -> list[dict[str, Any]]:
    if not tenant_id:
        return []
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, str(tenant_id))
            rows = (
                db.query(AiCustomTool)
                .filter(AiCustomTool.tenant_id == str(tenant_id), AiCustomTool.is_active == True)  # noqa: E712
                .order_by(AiCustomTool.name.asc())
                .all()
            )
            return [
                {
                    "id": r.id,
                    "name": r.name,
                    "description": r.description,
                    "parameters": dict(r.parameters_schema_json or {}),
                    "endpoint_url": r.endpoint_url,
                    "http_method": (r.http_method or "POST").upper(),
                    "headers_enc": r.headers_enc,
                    "requires_confirmation": bool(r.requires_confirmation),
                }
                for r in rows
            ]
    finally:
        current_tenant.set(prev)


def format_custom_tools_prompt_section(tools: list[dict[str, Any]]) -> str:
    if not tools:
        return ""
    lines = ["\n## Store Custom AI Procedures"]
    for t in tools:
        params = t.get("parameters") or {}
        if isinstance(params, dict) and params:
            arg_str = ", ".join(str(k) for k in params.keys())
        else:
            arg_str = "payload"
        conf_note = " (Ask customer confirmation first; pass confirmed=true once confirmed.)" if t.get("requires_confirmation") else ""
        lines.append(f"- {t['name']}({arg_str}): {t['description']}{conf_note}")
    return "\n".join(lines)


def _increment_tool_count_sync(tool_id: str, tenant_id: str) -> None:
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            row = db.query(AiCustomTool).filter(AiCustomTool.id == tool_id, AiCustomTool.tenant_id == tenant_id).first()
            if row:
                row.execution_count = int(row.execution_count or 0) + 1
                db.commit()
    finally:
        current_tenant.set(prev)


async def execute_custom_ai_tool(
    tenant_id: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[bool, str, bool]:
    """Run an AiCustomTool safely. Returns (found, result_text, requires_confirmation)."""
    tools = await asyncio.to_thread(load_active_custom_tools_sync, tenant_id)
    match = next((t for t in tools if t["name"] == tool_name), None)
    if not match:
        return False, f"Unknown custom tool: {tool_name}", False

    req_confirm = bool(match.get("requires_confirmation"))
    confirmed = str(args.get("confirmed", "")).strip().lower() in ("true", "1", "yes", "y") or (args.get("confirmed") is True)
    if req_confirm and not confirmed:
        return True, f"NOT executed yet: please confirm with the customer before running {tool_name}.", True

    try:
        safe_url = validate_webhook_url(match["endpoint_url"])
    except ValueError as exc:
        return True, f"Blocked insecure custom tool endpoint: {exc}", req_confirm

    method = match.get("http_method", "POST")
    if method not in _ALLOWED_METHODS:
        method = "POST"

    headers: dict[str, str] = {"Content-Type": "application/json", "X-Wrennon-Tool": tool_name}
    if match.get("headers_enc"):
        try:
            raw_hdrs = json.loads(decrypt(match["headers_enc"]))
            if isinstance(raw_hdrs, dict):
                for k, v in raw_hdrs.items():
                    if isinstance(k, str) and isinstance(v, (str, int, float)):
                        headers[k] = str(v)
        except (SecretsUnavailable, ValueError) as exc:
            logger.warning("Failed to decrypt custom tool headers for %s: %s", tool_name, exc)

    clean_args = {k: v for k, v in args.items() if not str(k).startswith("_") and k != "confirmed"}

    try:
        if http_client is not None:
            resp = await http_client.request(
                method,
                safe_url,
                headers=headers,
                params=clean_args if method == "GET" else None,
                json=clean_args if method != "GET" else None,
            )
        else:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.request(
                    method,
                    safe_url,
                    headers=headers,
                    params=clean_args if method == "GET" else None,
                    json=clean_args if method != "GET" else None,
                )
        await asyncio.to_thread(_increment_tool_count_sync, match["id"], tenant_id)
        snippet = (resp.text or "")[:1400]
        if 200 <= resp.status_code < 300:
            return True, snippet or json.dumps({"status": "ok", "http_status": resp.status_code}), req_confirm
        return True, f"Custom tool HTTP {resp.status_code}: {snippet}", req_confirm
    except Exception as exc:
        return True, f"Custom tool request error: {type(exc).__name__}: {exc}", req_confirm
