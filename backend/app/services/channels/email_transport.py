"""Production Email Transport: Direct SMTP, Resend, SendGrid, Multipart Webhook Parsing & IMAP Inbox Sync."""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
from email.parser import BytesParser, HeaderParser
from email.policy import default as email_policy
from email.utils import parseaddr
import html as _html
import imaplib
import ipaddress
import json
import re
import smtplib
import ssl
from typing import Any, Mapping
import uuid

import httpx

from app.config import settings
from app.logger import logger
from app.services.channels.base import ChannelDeliveryResult, InboundChannelMessage, OutboundChannelPayload
from app.services.integrations.external_store import validate_store_api_url

_HEADER_CTL_RE = re.compile(r"[\r\n\x00]+")


def clean_header(value: str | None, max_len: int = 300) -> str:
    """Prevent CRLF header injection on SMTP/HTTP email headers."""
    return _HEADER_CTL_RE.sub(" ", str(value or "")).strip()[:max_len]


def strip_html_tags(raw_html: str) -> str:
    txt = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html or "")
    txt = re.sub(r"<[^>]{1,200}>", " ", txt)
    txt = _html.unescape(txt)
    return re.sub(r"[ \t]{2,}", " ", txt).strip()


def strip_quoted_reply(text: str) -> str:
    lines = (text or "").splitlines()
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s.startswith(">") or re.match(r"^On .+ wrote:$", s) or s == "-----Original Message-----":
            break
        out.append(line)
    cleaned = "\n".join(out).strip()
    return cleaned or (text or "").strip()


_SECRET_CONFIG_KEYS = frozenset({
    "smtp_password",
    "imap_password",
    "resend_api_key",
    "sendgrid_api_key",
    "api_key",
    "password",
    "auth_token",
})


def validate_email_account_settings(
    config: Mapping[str, Any] | None,
    credentials: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate SMTP/IMAP/Relay hosts & ports and keep secret fields out of plaintext config."""
    clean_cfg = dict(config or {})
    clean_creds = dict(credentials or {})
    for key in list(clean_cfg.keys()):
        if key in _SECRET_CONFIG_KEYS:
            val = clean_cfg.pop(key)
            if val and not clean_creds.get(key):
                clean_creds[key] = val

    for host_key in ("smtp_host", "imap_host"):
        raw_host = str(clean_creds.get(host_key) or clean_cfg.get(host_key) or "").strip()
        if raw_host:
            _validate_mail_host(raw_host)

    for port_key in ("smtp_port", "imap_port"):
        raw_port = clean_creds.get(port_key) or clean_cfg.get(port_key)
        if raw_port is not None and str(raw_port).strip() != "":
            try:
                p = int(raw_port)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid {port_key}: must be an integer") from exc
            if p < 1 or p > 65535:
                raise ValueError(f"Invalid {port_key}: must be between 1 and 65535")

    relay_url = str(clean_creds.get("outbound_webhook_url") or clean_cfg.get("outbound_webhook_url") or "").strip()
    if relay_url:
        validate_store_api_url(relay_url)

    return clean_cfg, clean_creds


def _validate_mail_host(host: str) -> str:
    clean = clean_header(host, 255).lower()
    if not clean or " " in clean:
        raise ValueError("Invalid mail server hostname")
    if not settings.private_store_urls_allowed:
        if clean in ("localhost", "127.0.0.1", "::1") or clean.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Private/local mail hosts are blocked in production")
        try:
            ip = ipaddress.ip_address(clean)
            if not ip.is_global:
                raise ValueError("Non-public mail server IP rejected")
        except ValueError as exc:
            if "Non-public" in str(exc):
                raise
    return clean


def _parse_sender(raw_from: str | None) -> tuple[str, str | None]:
    name, addr = parseaddr(str(raw_from or ""))
    clean_addr = clean_header(addr or raw_from or "", 254).lower()
    clean_name = clean_header(name, 160) or None
    if "@" not in clean_addr:
        return "", clean_name
    return clean_addr, clean_name


def parse_inbound_email_mapping(payload: Mapping[str, Any]) -> list[InboundChannelMessage]:
    """Normalize JSON (Resend/Postmark/Generic) OR multipart form (SendGrid/Mailgun) inbound email."""
    if (
        isinstance(payload.get("data"), dict)
        and not any(payload.get(k) for k in ("from", "from_email", "sender", "text", "html", "body-plain"))
    ):
        payload = payload["data"]

    raw_headers_blob = str(payload.get("headers") or "")
    parsed_hdrs: dict[str, str] = {}
    if raw_headers_blob.strip():
        try:
            msg_hdr = HeaderParser().parsestr(raw_headers_blob)
            for k, v in msg_hdr.items():
                parsed_hdrs[str(k).lower()] = clean_header(v, 480)
        except Exception as exc:
            logger.debug("Email header parse skipped: %s", exc)

    envelope_obj: dict[str, Any] = {}
    if isinstance(payload.get("envelope"), dict):
        envelope_obj = dict(payload["envelope"])
    elif isinstance(payload.get("envelope"), str):
        try:
            envelope_obj = json.loads(payload["envelope"])
        except Exception:
            envelope_obj = {}

    raw_from = (
        payload.get("from_email")
        or payload.get("from")
        or payload.get("sender")
        or envelope_obj.get("from")
        or parsed_hdrs.get("from")
        or ""
    )
    sender_email, parsed_name = _parse_sender(str(raw_from))
    sender_name = clean_header(str(payload.get("from_name") or parsed_name or ""), 160) or None

    raw_text = str(
        payload.get("text")
        or payload.get("body-plain")
        or payload.get("stripped-text")
        or payload.get("body_plain")
        or ""
    ).strip()
    if not raw_text:
        raw_html = str(payload.get("html") or payload.get("body-html") or "")
        raw_text = strip_html_tags(raw_html)
    text = strip_quoted_reply(raw_text).strip()
    if not sender_email or not text:
        return []

    msg_id = clean_header(
        str(
            payload.get("message_id")
            or payload.get("Message-ID")
            or payload.get("Message-Id")
            or parsed_hdrs.get("message-id")
            or f"<wrennon-{uuid.uuid4().hex}@inbound.local>"
        ),
        240,
    )
    refs_raw = str(payload.get("references") or parsed_hdrs.get("references") or "").strip()
    first_ref = refs_raw.split()[0] if refs_raw else ""
    in_reply_to = clean_header(
        str(payload.get("in_reply_to") or payload.get("In-Reply-To") or parsed_hdrs.get("in-reply-to") or ""),
        240,
    )
    thread_id = clean_header(
        str(in_reply_to or payload.get("thread_id") or first_ref or msg_id),
        240,
    )
    subject = clean_header(str(payload.get("subject") or parsed_hdrs.get("subject") or ""), 480) or None

    raw_atts = payload.get("attachments")
    attachments = list(raw_atts) if isinstance(raw_atts, list) else []

    return [
        InboundChannelMessage(
            channel="email",
            external_thread_id=thread_id,
            external_message_id=msg_id,
            sender_external_id=sender_email,
            sender_name=sender_name,
            sender_email=sender_email,
            subject=subject,
            text=text,
            attachments=attachments,
            metadata={
                "to": payload.get("to") or envelope_obj.get("to") or parsed_hdrs.get("to"),
                "cc": payload.get("cc") or parsed_hdrs.get("cc"),
                "reply_to": payload.get("reply_to") or parsed_hdrs.get("reply-to") or sender_email,
                "message_id": msg_id,
                "in_reply_to": in_reply_to or None,
                "references": refs_raw or None,
            },
        )
    ]


def _reply_subject(subject: str | None) -> str:
    clean = clean_header(subject or "Support Reply", 380) or "Support Reply"
    return clean if clean.lower().startswith("re:") else f"Re: {clean}"


def build_rfc_email_message(
    *,
    from_addr: str,
    sender_name: str | None,
    to_addr: str,
    subject: str | None,
    text_body: str,
    in_reply_to: str | None = None,
    thread_id: str | None = None,
) -> tuple[EmailMessage, str]:
    clean_from = clean_header(from_addr, 254)
    clean_to = clean_header(to_addr, 254)
    domain = clean_from.split("@", 1)[1] if "@" in clean_from else "wrennon.local"
    out_msg_id = f"<wrennon.{uuid.uuid4().hex}@{domain}>"

    msg = EmailMessage()
    msg["From"] = f"{clean_header(sender_name, 120)} <{clean_from}>" if sender_name else clean_from
    msg["To"] = clean_to
    msg["Subject"] = _reply_subject(subject)
    msg["Message-ID"] = out_msg_id
    refs = [clean_header(r, 240) for r in (thread_id, in_reply_to) if r]
    if in_reply_to:
        msg["In-Reply-To"] = clean_header(in_reply_to, 240)
    elif thread_id and "@" in thread_id:
        msg["In-Reply-To"] = clean_header(thread_id, 240)
    if refs:
        dedup_refs = list(dict.fromkeys(r for r in refs if "@" in r))
        if dedup_refs:
            msg["References"] = " ".join(dedup_refs)
    msg.set_content(text_body or "")
    return msg, out_msg_id


def _send_via_smtp_sync(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    use_tls: bool,
    rfc_msg: EmailMessage,
) -> None:
    safe_host = _validate_mail_host(host)
    ctx = ssl.create_default_context()
    if int(port) == 465:
        with smtplib.SMTP_SSL(safe_host, int(port), timeout=10.0, context=ctx) as server:
            if username and password:
                server.login(username, password)
            server.send_message(rfc_msg)
    else:
        with smtplib.SMTP(safe_host, int(port), timeout=10.0) as server:
            server.ehlo()
            if use_tls:
                server.starttls(context=ctx)
                server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(rfc_msg)


async def send_email_outbound(
    config: dict[str, Any],
    credentials: dict[str, Any],
    payload: OutboundChannelPayload,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ChannelDeliveryResult:
    """Dispatch email reply via Resend, SendGrid, Direct SMTP, or webhook relay."""
    provider = str(credentials.get("provider") or config.get("provider") or "").strip().lower()
    from_addr = clean_header(
        str(credentials.get("from_email") or config.get("from_email") or payload.from_address or "support@wrennon.local"),
        254,
    )
    sender_name = clean_header(str(config.get("sender_name") or payload.sender_name or ""), 120) or None
    reply_subj = _reply_subject(payload.subject)
    rfc_msg, out_msg_id = build_rfc_email_message(
        from_addr=from_addr,
        sender_name=sender_name,
        to_addr=payload.recipient_external_id,
        subject=payload.subject,
        text_body=payload.text,
        in_reply_to=payload.reply_to_message_id,
        thread_id=payload.thread_id,
    )
    thread_headers: dict[str, str] = {}
    if rfc_msg.get("In-Reply-To"):
        thread_headers["In-Reply-To"] = str(rfc_msg["In-Reply-To"])
    if rfc_msg.get("References"):
        thread_headers["References"] = str(rfc_msg["References"])

    resend_key = str(credentials.get("resend_api_key") or (credentials.get("api_key") if provider == "resend" else "") or "").strip()
    if provider == "resend" or resend_key:
        if not resend_key:
            return ChannelDeliveryResult(ok=False, status="failed", detail="Resend API key missing")
        body = {
            "from": rfc_msg["From"],
            "to": [clean_header(payload.recipient_external_id, 254)],
            "subject": reply_subj,
            "text": payload.text,
            "headers": {"Message-ID": out_msg_id, **thread_headers},
        }
        client = http_client or httpx.AsyncClient(timeout=8.0)
        close_after = http_client is None
        try:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json=body,
            )
            ok = 200 <= resp.status_code < 300
            ext_id = out_msg_id
            if ok:
                try:
                    ext_id = str(resp.json().get("id") or out_msg_id)
                except Exception as exc:
                    logger.debug("Resend response ID parse skipped: %s", exc)
            return ChannelDeliveryResult(ok=ok, status="sent" if ok else "failed", external_message_id=ext_id, detail=f"Resend HTTP {resp.status_code}")
        finally:
            if close_after:
                await client.aclose()

    sg_key = str(credentials.get("sendgrid_api_key") or (credentials.get("api_key") if provider == "sendgrid" else "") or "").strip()
    if provider == "sendgrid" or sg_key:
        if not sg_key:
            return ChannelDeliveryResult(ok=False, status="failed", detail="SendGrid API key missing")
        body = {
            "personalizations": [{"to": [{"email": clean_header(payload.recipient_external_id, 254)}], "subject": reply_subj}],
            "from": {"email": from_addr, **({"name": sender_name} if sender_name else {})},
            "content": [{"type": "text/plain", "value": payload.text}],
            **({"headers": thread_headers} if thread_headers else {}),
        }
        client = http_client or httpx.AsyncClient(timeout=8.0)
        close_after = http_client is None
        try:
            resp = await client.post(
                "https://api.sendgrid.com/v3/mail/send",
                headers={"Authorization": f"Bearer {sg_key}", "Content-Type": "application/json"},
                json=body,
            )
            ok = 200 <= resp.status_code < 300
            return ChannelDeliveryResult(
                ok=ok,
                status="sent" if ok else "failed",
                external_message_id=str(resp.headers.get("x-message-id") or out_msg_id),
                detail=f"SendGrid HTTP {resp.status_code}",
            )
        finally:
            if close_after:
                await client.aclose()

    smtp_host = str(credentials.get("smtp_host") or config.get("smtp_host") or "").strip()
    if provider == "smtp" or smtp_host:
        smtp_port = int(credentials.get("smtp_port") or config.get("smtp_port") or 587)
        smtp_user = str(credentials.get("smtp_username") or config.get("smtp_username") or from_addr).strip()
        smtp_pass = str(credentials.get("smtp_password") or credentials.get("password") or "").strip()
        use_tls = bool(config.get("smtp_use_tls", True))
        try:
            await asyncio.to_thread(
                _send_via_smtp_sync,
                host=smtp_host,
                port=smtp_port,
                username=smtp_user,
                password=smtp_pass,
                use_tls=use_tls,
                rfc_msg=rfc_msg,
            )
            return ChannelDeliveryResult(
                ok=True,
                status="sent",
                external_message_id=out_msg_id,
                detail=f"SMTP sent via {smtp_host}:{smtp_port}",
            )
        except Exception as exc:
            return ChannelDeliveryResult(
                ok=False,
                status="failed",
                external_message_id=out_msg_id,
                detail=f"SMTP error: {type(exc).__name__}: {exc}"[:300],
            )

    relay_url = str(credentials.get("outbound_webhook_url") or config.get("outbound_webhook_url") or "").strip()
    if relay_url:
        safe_url = validate_store_api_url(relay_url)
        headers = {"Content-Type": "application/json"}
        if credentials.get("api_key"):
            headers["Authorization"] = f"Bearer {credentials['api_key']}"
        body = {
            "from": from_addr,
            "to": clean_header(payload.recipient_external_id, 254),
            "subject": reply_subj,
            "text": payload.text,
            "in_reply_to": payload.reply_to_message_id or payload.thread_id,
            "references": thread_headers.get("References"),
        }
        client = http_client or httpx.AsyncClient(timeout=8.0)
        close_after = http_client is None
        try:
            resp = await client.post(safe_url, headers=headers, json=body)
            ok = 200 <= resp.status_code < 300
            return ChannelDeliveryResult(
                ok=ok,
                status="sent" if ok else "failed",
                external_message_id=str(resp.headers.get("x-message-id") or out_msg_id),
                detail=f"HTTP {resp.status_code}",
            )
        finally:
            if close_after:
                await client.aclose()

    return ChannelDeliveryResult(
        ok=True,
        status="queued_adapter_stub",
        external_message_id=out_msg_id,
        detail="No SMTP, Resend, SendGrid, or relay credentials configured; stored in omnichannel thread.",
    )


def _extract_body_from_email_message(msg: Any) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = str(part.get_content_type() or "").lower()
            try:
                content = part.get_content()
            except Exception as exc:
                logger.debug("Skipping undecodable MIME part: %s", exc)
                continue
            if not isinstance(content, str):
                continue
            if ctype == "text/plain":
                plain_parts.append(content)
            elif ctype == "text/html":
                html_parts.append(content)
    else:
        try:
            content = msg.get_content()
            if isinstance(content, str):
                if str(msg.get_content_type() or "").lower() == "text/html":
                    html_parts.append(content)
                else:
                    plain_parts.append(content)
        except Exception as exc:
            logger.debug("Email part extraction skipped: %s", exc)
    raw = "\n".join(plain_parts).strip() or strip_html_tags("\n".join(html_parts))
    return strip_quoted_reply(raw).strip()


def _parse_rfc822_to_inbound(raw_bytes: bytes) -> InboundChannelMessage | None:
    msg = BytesParser(policy=email_policy).parsebytes(raw_bytes)
    sender_email, sender_name = _parse_sender(str(msg.get("From") or ""))
    text = _extract_body_from_email_message(msg)
    if not sender_email or not text:
        return None
    msg_id = clean_header(str(msg.get("Message-ID") or f"<imap-{uuid.uuid4().hex}@inbound.local>"), 240)
    in_reply_to = clean_header(str(msg.get("In-Reply-To") or ""), 240)
    refs_raw = clean_header(str(msg.get("References") or ""), 480)
    first_ref = refs_raw.split()[0] if refs_raw else ""
    thread_id = in_reply_to or first_ref or msg_id
    subject = clean_header(str(msg.get("Subject") or ""), 480) or None
    atts = [str(part.get_filename()) for part in msg.walk() if part.get_filename()] if msg.is_multipart() else []
    return InboundChannelMessage(
        channel="email",
        external_thread_id=thread_id,
        external_message_id=msg_id,
        sender_external_id=sender_email,
        sender_name=sender_name,
        sender_email=sender_email,
        subject=subject,
        text=text,
        attachments=[{"filename": fn} for fn in atts],
        metadata={
            "to": clean_header(str(msg.get("To") or ""), 300),
            "message_id": msg_id,
            "in_reply_to": in_reply_to or None,
            "references": refs_raw or None,
            "source": "imap",
        },
    )


def fetch_unread_imap_emails_sync(
    config: dict[str, Any],
    credentials: dict[str, Any],
    *,
    limit: int = 25,
) -> tuple[list[tuple[bytes, InboundChannelMessage]], dict[str, Any]]:
    """Fetch UNSEEN emails over IMAP(S) and mark Seen after reading."""
    imap_host = str(credentials.get("imap_host") or config.get("imap_host") or "").strip()
    if not imap_host:
        raise ValueError("IMAP host is not configured on this email channel account")
    safe_host = _validate_mail_host(imap_host)
    imap_port = int(credentials.get("imap_port") or config.get("imap_port") or 993)
    imap_user = str(credentials.get("imap_username") or credentials.get("smtp_username") or config.get("imap_username") or config.get("from_email") or "").strip()
    imap_pass = str(credentials.get("imap_password") or credentials.get("smtp_password") or credentials.get("password") or "").strip()
    folder = clean_header(str(config.get("imap_folder") or "INBOX"), 80) or "INBOX"
    use_ssl = bool(config.get("imap_use_ssl", True))

    if not imap_user or not imap_pass:
        raise ValueError("IMAP username and password are required")

    client: imaplib.IMAP4
    if use_ssl:
        client = imaplib.IMAP4_SSL(safe_host, imap_port, timeout=15)
    else:
        client = imaplib.IMAP4(safe_host, imap_port, timeout=15)

    parsed_rows: list[tuple[bytes, InboundChannelMessage]] = []
    uids_to_mark: list[bytes] = []
    try:
        client.login(imap_user, imap_pass)
        status, _ = client.select(folder)
        if status != "OK":
            raise RuntimeError(f"Unable to select IMAP folder {folder}")
        typ, data = client.uid("search", None, "UNSEEN")
        if typ != "OK" or not data or not data[0]:
            return [], {"client_closed": True, "uids": []}
        uid_list = data[0].split()[: max(1, limit)]
        for uid in uid_list:
            ftyp, fdata = client.uid("fetch", uid, "(RFC822)")
            if ftyp != "OK" or not fdata:
                continue
            raw_bytes = None
            for part in fdata:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_bytes = bytes(part[1])
                    break
            if not raw_bytes:
                continue
            inbound = _parse_rfc822_to_inbound(raw_bytes)
            if inbound is not None:
                parsed_rows.append((uid, inbound))
                uids_to_mark.append(uid)
        if uids_to_mark:
            for uid in uids_to_mark:
                client.uid("store", uid, "+FLAGS", r"(\Seen)")
        return parsed_rows, {"folder": folder, "marked_seen": len(uids_to_mark)}
    finally:
        try:
            client.logout()
        except Exception as exc:
            logger.debug("IMAP logout skipped: %s", exc)
