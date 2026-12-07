"""Automated Daily Database Backups & Continuous Uptime Monitoring + External Alerting."""

from __future__ import annotations

import asyncio
from contextlib import closing
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess  # nosec B404 - validated executable path without shell=True
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import text

from app.config import settings
from app.logger import logger
from app.services.integrations.external_store import validate_store_api_url

_STATE_LOCK = threading.Lock()
_LAST_STATUS: str | None = None
_LAST_ALERT_AT: dict[str, float] = {}
_MAX_UPTIME_HISTORY = 500
_MAX_BACKUP_MANIFESTS = 100


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _resolve_sqlite_path(db_url: str) -> Path | None:
    if not db_url.startswith("sqlite"):
        return None
    raw = db_url.split(":///", 1)[-1].split("?", 1)[0]
    if not raw or raw == ":memory:":
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (Path(__file__).resolve().parents[2] / raw).resolve()
    return p if p.exists() else None


def _backup_root(custom_dir: str | None = None) -> Path:
    raw = (custom_dir or settings.backup_dir or "./data/backups").strip()
    p = Path(raw)
    if not p.is_absolute():
        p = (Path(__file__).resolve().parents[2] / raw).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _uptime_log_path(custom_path: str | None = None) -> Path:
    if custom_path:
        p = Path(custom_path)
    else:
        p = (Path(__file__).resolve().parents[2] / "data" / "uptime_checks.jsonl").resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _upload_backup_to_s3_if_enabled(local_path: Path, s3_rel_key: str) -> str | None:
    if settings.storage_backend != "s3":
        return None
    try:
        from app.services.uploads import get_storage

        store = get_storage()
        store.put_bytes(s3_rel_key, local_path.read_bytes(), content_type="application/gzip")
        return s3_rel_key
    except Exception as exc:
        logger.warning("Off-site S3 backup upload failed for %s: %s", local_path.name, exc)
        return None


def _prune_old_backups(bdir: Path, retention_days: int) -> int:
    cutoff_ts = time.time() - max(1, int(retention_days)) * 86400
    removed = 0
    for f in bdir.iterdir():
        if not f.is_file() or f.name == "manifests.jsonl":
            continue
        if f.stat().st_mtime < cutoff_ts:
            try:
                f.unlink()
                removed += 1
            except OSError:
                logger.debug("Skipping prune for locked backup file %s", f.name)
    return removed


def _verify_backup_archive(archive_path: Path, expected_sha256: str | None, engine: str) -> tuple[bool, str | None]:
    """Decompress backup artifact, validate checksum, and integrity-check DB payload."""
    try:
        compressed = archive_path.read_bytes()
        if expected_sha256 and _sha256_bytes(compressed) != expected_sha256:
            return False, "SHA256 checksum mismatch"
        raw = gzip.decompress(compressed)
        if not raw:
            return False, "Decompressed backup is empty"
        if engine == "sqlite":
            with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tf:
                tmp_path = Path(tf.name)
                tf.write(raw)
            try:
                with closing(sqlite3.connect(str(tmp_path))) as conn:
                    res = conn.execute("PRAGMA quick_check").fetchone()
                    if not res or str(res[0]).lower() != "ok":
                        return False, f"SQLite quick_check returned {res}"
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif engine == "postgresql":
            head = raw[:4096].decode("utf-8", errors="replace")
            if "CREATE TABLE" not in head and "SET statement_timeout" not in head and "PostgreSQL database dump" not in head:
                return False, "PG dump header sanity check failed"
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:240]


def run_automated_backup_sync(
    *,
    trigger: str = "scheduled",
    backup_dir: str | None = None,
    retention_days: int | None = None,
) -> dict[str, Any]:
    """Create a compressed WAL-safe SQLite/PostgreSQL backup with restore verification & pruning."""
    bdir = _backup_root(backup_dir)
    keep_days = max(1, int(retention_days if retention_days is not None else settings.backup_retention_days))
    now = _now_utc()
    stamp = now.strftime("%Y%m%d_%H%M%S")
    db_url = settings.database_url
    sqlite_src = _resolve_sqlite_path(db_url)

    status = "ok"
    engine = "postgresql" if db_url.startswith("postgresql") else "sqlite"
    db_artifact: str | None = None
    db_size = 0
    db_sha256: str | None = None
    verified: bool | None = None
    verify_error: str | None = None
    s3_keys: list[str] = []
    error_msg: str | None = None

    try:
        with tempfile.TemporaryDirectory(prefix="wrennon_bk_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            if sqlite_src is not None:
                raw_copy = tmp_dir / f"db_{stamp}.sqlite"
                with closing(sqlite3.connect(str(sqlite_src))) as src_conn, closing(sqlite3.connect(str(raw_copy))) as dst_conn:
                    src_conn.backup(dst_conn)
                compressed = gzip.compress(raw_copy.read_bytes(), compresslevel=6)
                db_artifact = f"db_{stamp}.sqlite.gz"
                out_file = bdir / db_artifact
                out_file.write_bytes(compressed)
                db_size = len(compressed)
                db_sha256 = _sha256_bytes(compressed)
            elif engine == "postgresql":
                pg_dump_bin = shutil.which("pg_dump")
                if not pg_dump_bin:
                    raise RuntimeError("pg_dump binary not found on PATH for PostgreSQL backup")
                sync_dsn = db_url.replace("+asyncpg", "")
                parsed = urlparse(sync_dsn)
                env = os.environ.copy()
                if parsed.password:
                    env["PGPASSWORD"] = parsed.password
                clean_dsn = sync_dsn.replace(f":{parsed.password}@", "@") if parsed.password else sync_dsn
                proc = subprocess.run(  # nosec B603 - fixed binary + sanitized DSN, no shell=True
                    [pg_dump_bin, "--no-owner", "--no-privileges", clean_dsn],
                    capture_output=True,
                    env=env,
                    timeout=180,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.decode("utf-8", errors="replace")[:240] or "pg_dump failed")
                compressed = gzip.compress(proc.stdout, compresslevel=6)
                db_artifact = f"pg_{stamp}.sql.gz"
                out_file = bdir / db_artifact
                out_file.write_bytes(compressed)
                db_size = len(compressed)
                db_sha256 = _sha256_bytes(compressed)
            else:
                engine = "memory"

        if db_artifact and settings.backup_verify_after_create:
            verified, verify_error = _verify_backup_archive(bdir / db_artifact, db_sha256, engine)
            if not verified:
                status = "failed"
                error_msg = f"Backup verification failed: {verify_error}"

        if db_artifact and status == "ok":
            uploaded = _upload_backup_to_s3_if_enabled(bdir / db_artifact, f"backups/daily/{db_artifact}")
            if uploaded:
                s3_keys.append(uploaded)

        pruned = _prune_old_backups(bdir, keep_days)
    except Exception as exc:
        status = "failed"
        error_msg = f"{type(exc).__name__}: {exc}"[:300]
        pruned = 0
        logger.warning("Automated backup failed: %s", error_msg)

    record: dict[str, Any] = {
        "id": f"bk_{stamp}",
        "timestamp": now.isoformat(),
        "trigger": trigger,
        "status": status,
        "engine": engine,
        "db_file": db_artifact,
        "db_size_bytes": db_size,
        "sha256": db_sha256,
        "verified": verified,
        "verify_error": verify_error,
        "vector_backend": "pinecone",
        "s3_keys": s3_keys,
        "pruned_files": pruned,
        "retention_days": keep_days,
        "error": error_msg,
    }

    manifest_file = bdir / "manifests.jsonl"
    with _STATE_LOCK:
        existing: list[str] = []
        if manifest_file.exists():
            existing = [ln for ln in manifest_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        existing.append(json.dumps(record))
        manifest_file.write_text("\n".join(existing[-_MAX_BACKUP_MANIFESTS:]) + "\n", encoding="utf-8")

    return record


def list_backups_sync(*, backup_dir: str | None = None, limit: int = 25) -> dict[str, Any]:
    bdir = _backup_root(backup_dir)
    manifest_file = bdir / "manifests.jsonl"
    items: list[dict[str, Any]] = []
    if manifest_file.exists():
        for ln in manifest_file.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                items.append(json.loads(ln))
            except ValueError:
                continue
    items.reverse()
    sliced = items[: max(1, limit)]
    return {
        "automated_enabled": bool(settings.enable_automated_backups),
        "backup_dir": str(bdir),
        "retention_days": int(settings.backup_retention_days),
        "storage_backend": settings.storage_backend,
        "count": len(items),
        "last_backup": sliced[0] if sliced else None,
        "items": sliced,
    }


def _webhook_kind(url: str) -> str:
    low = (url or "").lower()
    if "hooks.slack.com" in low:
        return "slack"
    if "discord.com/api/webhooks" in low or "discordapp.com/api/webhooks" in low:
        return "discord"
    return "webhook"


async def dispatch_ops_alert(
    title: str,
    severity: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    force: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Dispatch infrastructure/uptime alerts to configured Slack/Discord/Webhook & Email channels."""
    cooldown = max(30, int(settings.uptime_alert_cooldown_seconds or 300))
    dedup_key = f"{severity}:{title}"
    now_mono = time.monotonic()
    with _STATE_LOCK:
        last_sent = _LAST_ALERT_AT.get(dedup_key, 0.0)
        if not force and (now_mono - last_sent < cooldown):
            return {"sent": False, "reason": "cooldown_suppressed", "channels": []}
        _LAST_ALERT_AT[dedup_key] = now_mono

    deliveries: list[dict[str, Any]] = []
    wh_url = (settings.alert_webhook_url or "").strip()
    if wh_url:
        try:
            safe_url = validate_store_api_url(wh_url)
            kind = _webhook_kind(safe_url)
            detail_lines = ", ".join(f"{k}={v}" for k, v in (details or {}).items())
            if kind == "slack":
                body: dict[str, Any] = {
                    "text": f"[{severity.upper()}] {title}: {message}" + (f" ({detail_lines})" if detail_lines else ""),
                }
            elif kind == "discord":
                body = {
                    "content": f"**[{severity.upper()}] {title}**\n{message}" + (f"\n`{detail_lines}`" if detail_lines else ""),
                }
            else:
                body = {
                    "service": "wrennon",
                    "severity": severity,
                    "title": title,
                    "message": message,
                    "details": details or {},
                    "timestamp": _now_utc().isoformat(),
                }
            client = http_client or httpx.AsyncClient(timeout=6.0)
            close_after = http_client is None
            try:
                resp = await client.post(safe_url, json=body)
                deliveries.append({
                    "channel": kind,
                    "ok": 200 <= resp.status_code < 300,
                    "status_code": resp.status_code,
                })
            finally:
                if close_after:
                    await client.aclose()
        except Exception as exc:
            deliveries.append({"channel": "webhook", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]})

    alert_email = (settings.alert_email_to or "").strip()
    if alert_email and (settings.alert_resend_api_key or settings.alert_smtp_host):
        try:
            from app.services.channels.base import OutboundChannelPayload
            from app.services.channels.email_transport import send_email_outbound

            cfg = {
                "provider": "resend" if settings.alert_resend_api_key else "smtp",
                "from_email": settings.alert_from_email or "alerts@wrennon.local",
                "sender_name": "Wrennon Ops Watchdog",
                "smtp_host": settings.alert_smtp_host,
                "smtp_port": int(settings.alert_smtp_port or 587),
                "smtp_username": settings.alert_smtp_username,
                "smtp_use_tls": True,
            }
            creds = {
                "resend_api_key": settings.alert_resend_api_key,
                "smtp_password": settings.alert_smtp_password,
            }
            detail_txt = "\n".join(f"- {k}: {v}" for k, v in (details or {}).items())
            em_res = await send_email_outbound(
                cfg,
                creds,
                OutboundChannelPayload(
                    recipient_external_id=alert_email,
                    subject=f"[Wrennon {severity.upper()}] {title}",
                    text=f"{message}\n\n{detail_txt}".strip(),
                    from_address=cfg["from_email"],
                    sender_name="Wrennon Ops Watchdog",
                ),
                http_client=http_client,
            )
            deliveries.append({"channel": "email", "ok": em_res.ok, "detail": em_res.detail})
        except Exception as exc:
            deliveries.append({"channel": "email", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]})

    return {
        "sent": any(d.get("ok") for d in deliveries),
        "configured": bool(wh_url or (alert_email and (settings.alert_resend_api_key or settings.alert_smtp_host))),
        "channels": deliveries,
    }


def _check_db_and_disk_sync() -> dict[str, Any]:
    from app.db.session import SessionLocal

    t0 = time.perf_counter()
    db_ok = True
    db_err = None
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception as exc:
        db_ok = False
        db_err = f"{type(exc).__name__}: {exc}"[:160]
    db_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    disk_free_gb = 0.0
    try:
        du = shutil.disk_usage(Path(__file__).resolve().parents[2])
        disk_free_gb = round(du.free / (1024**3), 2)
    except Exception as exc:
        logger.debug("Disk usage check skipped: %s", exc)

    return {"database_ok": db_ok, "db_latency_ms": db_ms, "db_error": db_err, "disk_free_gb": disk_free_gb}


async def run_uptime_probe(
    *,
    trigger_alerts: bool = True,
    history_path: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Run health & uptime checks across DB, Redis, Pinecone config, Disk, and configured URLs."""
    global _LAST_STATUS
    t0 = time.perf_counter()
    db_info = await asyncio.to_thread(_check_db_and_disk_sync)

    redis_status = "memory_stub"
    redis_ok = True
    try:
        from app.api.agent import DummyRedis, get_redis

        rc = get_redis()
        if not isinstance(rc, DummyRedis) and getattr(rc, "ping", None):
            await rc.ping()
            redis_status = "connected"
    except Exception:
        redis_ok = False
        redis_status = "offline"

    pinecone_status = "mocked" if settings.pinecone_api_key == "YOUR_NEW_PINECONE_API_KEY" else "configured"

    external_checks: list[dict[str, Any]] = []
    probe_urls = [u.strip() for u in (settings.uptime_probe_urls or "").split(",") if u.strip()]
    if probe_urls:
        client = http_client or httpx.AsyncClient(timeout=4.0)
        close_after = http_client is None
        try:
            for u in probe_urls[:8]:
                t_u = time.perf_counter()
                try:
                    safe_u = validate_store_api_url(u)
                    resp = await client.get(safe_u)
                    external_checks.append({
                        "url": safe_u,
                        "ok": 200 <= resp.status_code < 400,
                        "status_code": resp.status_code,
                        "latency_ms": round((time.perf_counter() - t_u) * 1000.0, 2),
                    })
                except Exception as exc:
                    external_checks.append({
                        "url": u,
                        "ok": False,
                        "error": type(exc).__name__,
                        "latency_ms": round((time.perf_counter() - t_u) * 1000.0, 2),
                    })
        finally:
            if close_after:
                await client.aclose()

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ext_ok = all(x.get("ok") for x in external_checks) if external_checks else True
    if not db_info["database_ok"]:
        overall = "down"
    elif not redis_ok or not ext_ok:
        overall = "degraded"
    else:
        overall = "operational"

    entry = {
        "timestamp": _now_utc().isoformat(),
        "status": overall,
        "ok": overall == "operational",
        "latency_ms": total_ms,
        "db_latency_ms": db_info["db_latency_ms"],
        "database": "healthy" if db_info["database_ok"] else "unhealthy",
        "redis": redis_status,
        "pinecone": pinecone_status,
        "disk_free_gb": db_info["disk_free_gb"],
        "external_probes": external_checks,
    }

    log_p = _uptime_log_path(history_path)
    with _STATE_LOCK:
        prev_status = _LAST_STATUS
        _LAST_STATUS = overall
        lines: list[str] = []
        if log_p.exists():
            lines = [ln for ln in log_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        lines.append(json.dumps(entry))
        log_p.write_text("\n".join(lines[-_MAX_UPTIME_HISTORY:]) + "\n", encoding="utf-8")

    alert_result = None
    if trigger_alerts:
        if overall != "operational":
            alert_result = await dispatch_ops_alert(
                f"Wrennon Cluster {overall.upper()}",
                "critical" if overall == "down" else "warning",
                f"Health probe reported {overall}: db={entry['database']}, redis={redis_status}",
                details={"latency_ms": total_ms, "disk_free_gb": db_info["disk_free_gb"]},
                force=(prev_status == "operational"),
                http_client=http_client,
            )
        elif prev_status in ("down", "degraded"):
            alert_result = await dispatch_ops_alert(
                "Wrennon Cluster RECOVERED",
                "resolved",
                "All monitored services (Database, Redis, External Probes) returned to operational status.",
                details={"latency_ms": total_ms},
                force=True,
                http_client=http_client,
            )

    entry["alert_dispatch"] = alert_result
    return entry


def get_monitoring_snapshot_sync(
    *,
    history_path: str | None = None,
    backup_dir: str | None = None,
) -> dict[str, Any]:
    """Return uptime SLA %, recent health probes, alert channel status & backup history."""
    log_p = _uptime_log_path(history_path)
    checks: list[dict[str, Any]] = []
    if log_p.exists():
        for ln in log_p.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                checks.append(json.loads(ln))
            except ValueError:
                continue

    total = len(checks)
    passed = sum(1 for c in checks if c.get("ok"))
    lats = [float(c.get("latency_ms") or 0.0) for c in checks]
    p95 = 0.0
    if lats:
        ordered = sorted(lats)
        p95 = round(ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))], 2)
    wh_url = (settings.alert_webhook_url or "").strip()
    em_to = (settings.alert_email_to or "").strip()

    return {
        "uptime": {
            "uptime_pct": round(100.0 * passed / total, 2) if total else 100.0,
            "total_checks": total,
            "passed_checks": passed,
            "failed_checks": total - passed,
            "avg_latency_ms": round(sum(lats) / total, 2) if total else 0.0,
            "p95_latency_ms": p95,
            "current_status": checks[-1]["status"] if checks else "operational",
            "last_check_at": checks[-1]["timestamp"] if checks else None,
            "recent_checks": list(reversed(checks[-25:])),
        },
        "alerting": {
            "webhook_configured": bool(wh_url),
            "webhook_kind": _webhook_kind(wh_url) if wh_url else None,
            "email_configured": bool(em_to and (settings.alert_resend_api_key or settings.alert_smtp_host)),
            "email_recipient": em_to or None,
            "cooldown_seconds": int(settings.uptime_alert_cooldown_seconds or 300),
            "prometheus_enabled": True,
            "metrics_protected": bool(settings.metrics_token),
            "probe_urls_count": len([u for u in (settings.uptime_probe_urls or "").split(",") if u.strip()]),
        },
        "backups": list_backups_sync(backup_dir=backup_dir, limit=15),
    }
