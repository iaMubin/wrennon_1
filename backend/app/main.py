from __future__ import annotations

import asyncio
import os
import re
import time as _time_mod
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
import warnings

# Suppress known noisy third-party warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, module="pydantic")
warnings.filterwarnings("ignore", category=PendingDeprecationWarning, module="sentry_sdk")
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, HTMLResponse, RedirectResponse

from contextlib import asynccontextmanager

from app.api.agent import router as agent_router
from app.api.admin import router as admin_router
from app.api.chat import router as chat_router
from app.api.uploads import router as uploads_router
from app.api.analytics import router as analytics_router
from app.api.copilot import router as copilot_router
from app.api.public_kb import router as public_kb_router
from app.api.store import router as store_router
from app.api.automations import router as automations_router
from app.api.channel_ingress import router as channel_ingress_router
from app.api.store_returns_admin import router as store_returns_admin_router
from app.api.kb import router as kb_router
from app.api.crm import router as crm_router
from app.api.omnichannel import router as omnichannel_router
from app.api.platform_suite import router as platform_suite_router
from app.config import settings
from app.core.tracing import TraceContextASGI, init_telemetry, instrument_sqlalchemy_engines, shutdown_telemetry
from app.db.models import Agent
from app.db.session import SessionLocal, engine
from app.logger import logger
from app.realtime.websocket_routes import router as realtime_router
from app.realtime.connection_manager import broadcast, manager as ws_manager
from app.services.scheduler import start_background_loops, stop_background_loops
from app.services.telemetry import flush_llm_usage_queue, request_id_context

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration

from app.limiter import limiter

# Initialize Sentry
_SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "x-wrennon-client"}


def _scrub_sentry_event(event, hint):
    """Chat transcripts, tokens and customer PII must never be shipped to a third party.
    Drop request bodies/cookies/query strings (the WS auth token used to ride in ?token=)
    and mask credential headers."""
    req = event.get("request") or {}
    for key in ("data", "cookies", "query_string"):
        req.pop(key, None)
    headers = req.get("headers")
    if isinstance(headers, dict):
        for h in list(headers):
            if h.lower() in _SENSITIVE_HEADERS:
                headers[h] = "[Filtered]"
    return event


def _drop_app_log_breadcrumbs(crumb, hint):
    # The app logger's INFO lines include customer-derived text; keep them out of Sentry.
    return None if crumb.get("category") == "wrennon" else crumb


if os.environ.get("SENTRY_DSN"):
    sentry_sdk.init(
        dsn=os.environ.get("SENTRY_DSN"),
        environment=settings.app_env,
        send_default_pii=False,
        max_request_body_size="never",
        # 100% tracing + profiling is both costly and a data-volume/privacy risk; sample instead.
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
        profiles_sample_rate=float(os.environ.get("SENTRY_PROFILES_SAMPLE_RATE", "0")),
        before_send=_scrub_sentry_event,
        before_breadcrumb=_drop_app_log_breadcrumbs,
        integrations=[FastApiIntegration()],
    )

def _warn_about_plaintext_2fa_secrets() -> None:
    """Loud startup hint when 2FA secrets sit unencrypted in the database."""
    from app.db.models import Agent
    from app.db.session import SessionLocal
    from app.security import secrets_box
    from app.security.totp_store import PREFIX

    try:
        with SessionLocal() as db:
            n = db.query(Agent).filter(Agent.totp_secret.isnot(None), ~Agent.totp_secret.like(PREFIX + "%")).count()
    except Exception:  # noqa: BLE001 - never block startup on a diagnostic  # nosec B110
        return
    if n and secrets_box.is_configured():
        logger.info(f"{n} agent(s) still have a plaintext 2FA secret; they are encrypted at their next login "
                    f"(or now: python scripts/encrypt_totp_secrets.py)")
    elif n:
        logger.warning(f"{n} agent(s) have an UNENCRYPTED 2FA secret in the database. Set SECRETS_ENCRYPTION_KEY, "
                       f"then run: python scripts/encrypt_totp_secrets.py")


def _log_dfu_startup_readiness() -> None:
    if settings.app_env == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    critical, warnings_list = settings.get_dfu_readiness_issues()
    for msg in critical:
        logger.warning("DFU Readiness [CRITICAL]: %s", msg)
    for msg in warnings_list:
        logger.info("DFU Readiness [WARN]: %s", msg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_telemetry(app)
    instrument_sqlalchemy_engines(engine)
    logger.info("Connecting to Redis Pub/Sub...")
    try:
        await broadcast.connect()
    except Exception as e:
        logger.warning(f"Failed to connect to Redis Pub/Sub: {e}. Running in single-instance mode without Redis.")

    await asyncio.to_thread(_warn_about_plaintext_2fa_secrets)
    _log_dfu_startup_readiness()
    bg_tasks = start_background_loops(settings.run_role)
    try:
        yield
    finally:
        await ws_manager.close_all(code=1001, reason="Server shutting down")
        await stop_background_loops(bg_tasks)
        await flush_llm_usage_queue()
        from app.services.storage import close_shared_s3_client
        close_shared_s3_client()
        shutdown_telemetry()
        logger.info("Disconnecting from Redis Pub/Sub...")
        try:
            await broadcast.disconnect()
        except Exception as e:
            logger.debug(f"Error disconnecting from Redis Pub/Sub: {e}")

logger.info("Starting Wrennon Showcase Agent...")
app = FastAPI(
    title="Wrennon Intelligence Platform",
    description="Multi-tenant AI Reasoning Cluster, Storefront WebSockets, and Enterprise Governance API Reference",
    version="0.2.0",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

_allow_all = settings.cors_origins_list == ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=not _allow_all,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization", "Content-Type", "X-Wrennon-Client",
        "X-Wrennon-Tenant-Key", "X-Tenant-Key", "X-Tenant-ID",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(TraceContextASGI)


@app.middleware("http")
async def add_security_headers(request, call_next):
    """Baseline security headers on every response.

    NOTE on Content-Security-Policy: this app is sometimes deployed
    cross-origin (a static frontend on Vercel/Netlify calling this API on
    a separate Render domain via fetch()/WebSocket — see BACKEND_URL in
    frontend/widget.js), and widget.js/agent.js both rely on inline
    onclick="..." handlers and inline style="..." throughout. A strict
    CSP (no 'unsafe-inline', connect-src 'self') would break both of
    those today. This is a deliberately pragmatic baseline — it still
    blocks plugins/objects, restricts embedding, and stops the page from
    loading resources off arbitrary origins — not the end state.
    Tightening script-src/style-src further means migrating inline
    handlers to addEventListener() plus a nonce or hash. connect-src is
    already pinned to this server's own origin (see below).

    style-src/font-src explicitly allow fonts.googleapis.com/fonts.gstatic.com
    because the app's branded fonts (Big Shoulders Display, Inter, JetBrains
    Mono) load from there — the first version of this CSP omitted both and
    silently broke every custom font across the app (visible as headings/
    logo text rendering in a generic fallback font) without throwing any
    visible error, just a CSP violation in the browser console.

    script-src explicitly allows cdn.jsdelivr.net because agent/index.html
    loads Chart.js from there. Same failure mode as the font issue above:
    omitting it doesn't error visibly on the page, it just silently blocks
    the script tag, so `Chart` is undefined, initCharts() throws, and every
    chart on the Home and Analytics views stays blank even though the
    underlying API calls succeed.
    """
    incoming_request_id = request.headers.get("x-request-id", "")
    request_id = incoming_request_id if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", incoming_request_id) else uuid.uuid4().hex
    context_token = request_id_context.set(request_id)
    try:
        response = await call_next(request)
    finally:
        request_id_context.reset(context_token)
    response.headers["X-Request-ID"] = request_id
    origin = request.headers.get("origin")
    if origin and "access-control-allow-origin" not in response.headers:
        if settings.app_env != "production" and ("localhost" in origin or "127.0.0.1" in origin):
            response.headers["access-control-allow-origin"] = origin
            response.headers["access-control-allow-credentials"] = "true"
    if "access-control-allow-origin" not in response.headers and "access-control-allow-credentials" in response.headers:
        del response.headers["access-control-allow-credentials"]
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), geolocation=(), microphone=(self)"
    if request.url.path.endswith((".js", ".css", ".html")) or "/agent" in request.url.path:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    if settings.app_env == "production":
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    # connect-src is pinned to this server (plus its own ws/wss origin). The previous
    # `https: wss:` let any injected script exfiltrate data to an arbitrary host.
    # (Pages served from a different origin, e.g. Vercel, get their CSP from vercel.json.)
    host = request.headers.get("host", "")
    if re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", host):
        connect_src = f"'self' wss://{host}" + (f" ws://{host}" if settings.app_env != "production" else "")
    else:
        connect_src = "'self'"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https:; "
        "media-src 'self' https:; "
        f"connect-src {connect_src}; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'self';"
    )
    return response

# Auto-create default admin agent if none exist.
#
# This whole module executes once per worker process (WEB_CONCURRENCY
# workers all import app.main independently), so two workers can race
# here: both see count() == 0 and both try to insert the same username.
# Agent.username has a unique constraint, so the loser of that race would
# previously crash the whole worker on an uncaught IntegrityError. Catch
# it specifically (not a blanket Exception) and just re-read what the
# winning worker inserted — that's the correct outcome, not an error.
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

with SessionLocal() as db:
    effective_hash = settings.agent_password_hash
    if effective_hash and not effective_hash.startswith("$2"):
        from app.auth.security import hash_password
        effective_hash = hash_password(effective_hash)

    # Create one configured admin for this merchant. Never ship shared credentials,
    # overwrite a password changed in the dashboard, or delete accounts at startup.
    if effective_hash:
        admin_agent = db.query(Agent).execution_options(skip_tenant_filter=True).filter(
            or_(
                func.lower(Agent.username) == settings.agent_username.lower(),
                Agent.username == settings.agent_username,
            )
        ).first()
        if not admin_agent:
            logger.info("Creating initial admin account: %s", settings.agent_username)
            db.add(Agent(
                username=settings.agent_username,
                full_name=settings.agent_username.capitalize(),
                password_hash=effective_hash,
                role="admin",
                employee_id="EMP-1001",
            ))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        elif settings.force_admin_password_reset:
            admin_agent.password_hash = effective_hash
            admin_agent.token_version = (admin_agent.token_version or 0) + 1
            db.commit()
            logger.warning("Forced configured admin password reset; existing admin sessions were revoked.")

    # Backfill full_name for existing agents
    agents_without_name = db.query(Agent).filter(Agent.full_name == None).all()
    for a in agents_without_name:
        a.full_name = a.username.capitalize()
    if agents_without_name:
        db.commit()

    # Backfill employee_id for any existing agents
    agents_without_id = db.query(Agent).filter(Agent.employee_id == None).all()
    for i, a in enumerate(agents_without_id):
        # Generate a unique ID (we use their ID hash or just EMP- + random string, but simpler: EMP-100X)
        import random
        a.employee_id = f"EMP-{random.randint(1000, 9999)}"  # nosec B311
    if agents_without_id:
        db.commit()

    # NOTE: the manual "ALTER TABLE ... " fallback migrations that used to
    # live here have been removed. Every column they added (sentiment,
    # language, intent_category, author_username, token_version) is now
    # covered by a proper Alembic migration, and start.sh already runs
    # `alembic upgrade head` once, sequentially, before any uvicorn worker
    # is started — so this block was fully redundant. Keeping it was also
    # a latent bug: this whole module executes at *import* time, once per
    # worker process, so with WEB_CONCURRENCY > 1 several workers could run
    # overlapping ALTER TABLE statements against the same database at once.
    # If you ever need an ad-hoc column backfill again, put it in a real
    # Alembic migration (see backend/alembic/versions/) instead of here.

app.include_router(chat_router, prefix="/api")
app.include_router(agent_router, prefix="/api")
app.include_router(admin_router, prefix="/api")
app.include_router(analytics_router, prefix="/api/analytics")
app.include_router(copilot_router, prefix="/api/copilot")
app.include_router(public_kb_router, prefix="/api/public/kb")
app.include_router(store_router, prefix="/api/store")
app.include_router(automations_router)
app.include_router(channel_ingress_router)
app.include_router(store_returns_admin_router)
from app.api.v1_public import router as v1_public_router
app.include_router(v1_public_router, prefix="/api/v1", tags=["Public API v1"])
app.include_router(crm_router, prefix="/api/crm", tags=["CRM"])
app.include_router(omnichannel_router, prefix="/api", tags=["Omnichannel"])
app.include_router(platform_suite_router, prefix="/api", tags=["Platform Suite"])
app.include_router(kb_router)
app.include_router(realtime_router)  # no /api prefix — /ws/... paths


@app.api_route("/health", methods=["GET", "HEAD"], tags=["Health"])
def health() -> dict:
    """Liveness: the process is up. Deliberately checks nothing external."""
    return {"status": "ok"}


@app.api_route("/ready", methods=["GET", "HEAD"], tags=["Health"])
async def ready():
    """Database is always required; production also requires Redis because
    authentication throttles and cross-worker WebSocket fanout depend on it."""
    import asyncio
    from fastapi.responses import JSONResponse
    from sqlalchemy import text
    from app.api.agent import get_redis

    checks = {}

    def _db_ping():
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(asyncio.to_thread(_db_ping), timeout=3)
        checks["database"] = "ok"
    except Exception as e:
        logger.error(f"Readiness: database check failed: {type(e).__name__}")
        checks["database"] = "down"

    try:
        ping = getattr(get_redis(), "ping", None)
        if ping is not None:
            await asyncio.wait_for(ping(), timeout=2)
        checks["redis"] = "ok"
    except Exception as e:
        logger.warning(f"Readiness: redis check failed: {type(e).__name__}")
        checks["redis"] = "degraded"

    healthy = checks["database"] == "ok" and (
        settings.app_env != "production" or checks["redis"] == "ok"
    )
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ready" if healthy else "unavailable", "checks": checks},
    )



app.include_router(uploads_router)  # signed-link file serving (see app/api/uploads.py)

# Mount the frontend directory to serve the dashboard and the widget
# The frontend agent files have been copied to backend/app/static/agent 
# so they are guaranteed to be in the Docker image.
static_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
frontend_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "frontend")


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/agent/favicon.ico", include_in_schema=False)
async def favicon_ico():
    for base in [frontend_path, static_path]:
        path = os.path.join(base, "favicon.ico")
        if os.path.exists(path):
            return FileResponse(path, media_type="image/x-icon")
    return Response(status_code=404)


@app.get("/favicon.svg", include_in_schema=False)
@app.get("/agent/favicon.svg", include_in_schema=False)
async def favicon_svg():
    for base in [frontend_path, static_path]:
        path = os.path.join(base, "favicon.svg")
        if os.path.exists(path):
            return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=404)


_AGENT_DP_RE = re.compile(r"^[0-9a-f]{32}\.(?:png|jpg|jpeg|webp|gif)$")


@app.get("/agent/images/uploads/{filename}", include_in_schema=False)
async def get_agent_dp(filename: str):
    """Serve agent avatars from persistent UPLOAD_DIR first, falling back to legacy static dir."""
    if not _AGENT_DP_RE.fullmatch(filename):
        return Response(status_code=404)
    from app.services.uploads import UPLOAD_DIR

    candidates = [
        os.path.join(UPLOAD_DIR, "agent_dps", filename),
        os.path.join(static_path, "agent", "images", "uploads", filename),
        os.path.join(frontend_path, "agent", "images", "uploads", filename),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return FileResponse(
                path,
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=86400"},
            )
    if settings.storage_backend == "s3":
        import mimetypes
        from app.services.uploads import get_storage
        raw = await asyncio.to_thread(get_storage().get_bytes, f"avatars/{filename}")
        if raw is not None:
            media_type = mimetypes.guess_type(filename)[0] or "image/png"
            return Response(content=raw, media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})
    return Response(status_code=404)


_APP_BOOT_MONO = _time_mod.monotonic()


def _metrics_authorized(request: Request) -> bool:
    import hmac
    import ipaddress
    from app.auth.security import decode_access_token

    raw_auth = request.headers.get("authorization", "")
    bearer = raw_auth[7:].strip() if raw_auth.startswith("Bearer ") else ""
    if settings.metrics_token and bearer and hmac.compare_digest(bearer, settings.metrics_token):
        return True

    cookie_tok = (request.cookies.get("access_token") or "").replace("Bearer ", "").strip()
    jwt_tok = bearer or cookie_tok
    if jwt_tok:
        claims = decode_access_token(jwt_tok)
        if claims and claims.get("sub"):
            with SessionLocal() as db:
                ag = db.query(Agent).execution_options(skip_tenant_filter=True).filter_by(username=claims["sub"]).first()
                if ag and ag.token_version == claims.get("tv") and ag.role in ("manager", "admin"):
                    return True

    if settings.app_env != "production":
        return True

    if not request.headers.get("x-forwarded-for") and not request.headers.get("cf-connecting-ip"):
        peer = request.client.host.strip() if (request.client and request.client.host) else ""
        try:
            addr = ipaddress.ip_address(peer)
            if addr.is_loopback or addr.is_private:
                return True
        except ValueError:
            pass
    return False


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    """Prometheus text exposition endpoint restricted to scrapers/operators."""
    if not _metrics_authorized(request):
        return Response(status_code=403, content="Forbidden")
    from app.realtime.connection_manager import manager as ws_mgr
    from app.services.circuit_breaker import cohere_breaker, groq_breaker, openrouter_breaker, pinecone_breaker
    from app.services.metrics import metrics as slo_metrics

    uptime = max(0.0, _time_mod.monotonic() - _APP_BOOT_MONO)
    state_map = {"closed": 0.0, "half_open": 1.0, "open": 2.0}
    gauges: list[tuple[str, str, float, dict[str, str] | None]] = [
        ("wrennon_up", "Application process health (1 = up).", 1.0, None),
        ("wrennon_uptime_seconds", "Process uptime in seconds.", uptime, None),
        (
            "wrennon_ws_customer_connections",
            "Active customer WebSocket connections on worker.",
            float(len(ws_mgr._customer_connections)),
            None,
        ),
        (
            "wrennon_ws_agent_connections",
            "Active agent WebSocket connections on worker.",
            float(len(ws_mgr._agent_connections)),
            None,
        ),
    ]
    for b_name, br in (
        ("groq", groq_breaker),
        ("openrouter", openrouter_breaker),
        ("cohere", cohere_breaker),
        ("pinecone", pinecone_breaker),
    ):
        gauges.append((
            "wrennon_circuit_breaker_state",
            "Provider circuit breaker state (0=closed, 1=half_open, 2=open).",
            state_map.get(br.state, 0.0),
            {"provider": b_name},
        ))

    pool = getattr(engine, "pool", None)
    if pool is not None and callable(getattr(pool, "size", None)) and callable(getattr(pool, "checkedout", None)):
        try:
            gauges.append(("wrennon_db_pool_size", "Configured SQLAlchemy pool size.", float(pool.size()), None))
            gauges.append(("wrennon_db_pool_checked_out", "Checked-out SQLAlchemy connections.", float(pool.checkedout()), None))
        except Exception:  # nosec B110
            pass

    body = slo_metrics.render_prometheus_text(gauges)
    return Response(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/images/wren-mark.svg", include_in_schema=False)
@app.get("/agent/images/wren-mark.svg", include_in_schema=False)
async def wren_mark_logo():
    for base in [frontend_path, static_path]:
        for sub in [
            os.path.join("agent", "images", "wren-mark.svg"),
            os.path.join("images", "wren-mark.svg"),
        ]:
            path = os.path.join(base, sub)
            if os.path.exists(path):
                return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=404)


@app.get("/images/merchant-mark.svg", include_in_schema=False)
@app.get("/agent/images/merchant-mark.svg", include_in_schema=False)
async def merchant_mark_logo():
    for base in [frontend_path, static_path]:
        for sub in [
            os.path.join("agent", "images", "merchant-mark.svg"),
            os.path.join("images", "merchant-mark.svg"),
        ]:
            path = os.path.join(base, sub)
            if os.path.exists(path):
                return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=404)


@app.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
async def custom_docs_page():
    docs_file = os.path.join(static_path, "docs.html")
    if os.path.exists(docs_file):
        return FileResponse(docs_file, media_type="text/html")
    for base in [frontend_path, static_path]:
        path = os.path.join(base, "docs.html")
        if os.path.exists(path):
            return FileResponse(path, media_type="text/html")
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="Wrennon Intelligence Platform · Core API Reference",
        swagger_favicon_url="/favicon.svg"
    )

@app.get("/portal/{tenant_slug}", include_in_schema=False)
@app.get("/portal/{tenant_slug}/", include_in_schema=False)
@app.get("/portal/{tenant_slug}/{file_path:path}", include_in_schema=False)
async def tenant_portal_dispatcher(tenant_slug: str, file_path: str = ""):
    if settings.enforce_single_merchant and tenant_slug.lower() not in {"default", "wrennon"}:
        return Response(status_code=404)
    clean_path = file_path.strip("/")
    if not clean_path or clean_path == "":
        clean_path = "index.html"

    is_northbound = "northbound" in tenant_slug.lower()
    tenant_name = "Northbound Goods" if is_northbound else "Wrennon"
    tenant_logo = "images/merchant-mark.svg" if is_northbound else "images/wren-mark.svg"

    # HTML files: dynamically inject <base href="/portal/{tenant_slug}/"> and tenant branding
    if clean_path in ["index.html", "admin_dashboard.html"]:
        for base in [frontend_path, static_path]:
            full = os.path.join(base, "agent", clean_path)
            if os.path.exists(full) and os.path.isfile(full):
                content = await asyncio.to_thread(Path(full).read_text, encoding="utf-8")

                target_base = f'<base href="/portal/{tenant_slug}/">'
                if "<base href=" in content:
                    content = re.sub(r'<base\s+href=["\'][^"\']*["\']\s*/?>', target_base, content, count=1)
                else:
                    content = content.replace("<head>", f"<head>\n{target_base}", 1)

                if clean_path == "index.html":
                    content = re.sub(r'<title>.*?</title>', f'<title>{tenant_name} · Agent Workspace</title>', content, count=1)
                    if is_northbound:
                        content = content.replace('images/wren-mark.svg', tenant_logo)
                        content = re.sub(r'<span class="brand-name">.*?</span>', f'<span class="brand-name">{tenant_name}</span>', content)
                        content = re.sub(r'title="Wrennon.*?"', f'title="{tenant_name}"', content)
                        content = re.sub(r'alt="Wrennon.*?"', f'alt="{tenant_name} Logo"', content)
                elif clean_path == "admin_dashboard.html":
                    content = re.sub(r'<title>.*?</title>', f'<title>Admin Dashboard — {tenant_name}</title>', content, count=1)
                    if is_northbound:
                        content = content.replace('images/wren-mark.svg', tenant_logo)
                        content = re.sub(r'title="Wrennon.*?"', f'title="{tenant_name}"', content)
                        content = re.sub(r'alt="Wrennon.*?"', f'alt="{tenant_name}"', content)

                return HTMLResponse(content=content, media_type="text/html")

    # Static assets (JS, CSS, SVGs, etc.) under /portal/{tenant_slug}/
    for base in [frontend_path, static_path]:
        full = os.path.abspath(os.path.join(base, "agent", clean_path))
        base_agent = os.path.abspath(os.path.join(base, "agent"))
        if full.startswith(base_agent) and os.path.exists(full) and os.path.isfile(full):
            media_type = None
            if full.endswith(".js"):
                media_type = "application/javascript"
            elif full.endswith(".css"):
                media_type = "text/css"
            elif full.endswith(".svg"):
                media_type = "image/svg+xml"
            elif full.endswith(".png"):
                media_type = "image/png"
            elif full.endswith(".ico"):
                media_type = "image/x-icon"
            return FileResponse(full, media_type=media_type)

    return Response(status_code=404)


@app.get("/agent/northbound-goods", include_in_schema=False)
@app.get("/agent/northbound-goods/", include_in_schema=False)
async def redirect_agent_northbound():
    if settings.enforce_single_merchant:
        return Response(status_code=404)
    return RedirectResponse(url="/portal/northbound-goods/", status_code=307)


@app.get("/agent/wrennon", include_in_schema=False)
@app.get("/agent/wrennon/", include_in_schema=False)
async def redirect_agent_wrennon():
    return RedirectResponse(url="/portal/wrennon/", status_code=307)


if os.path.exists(frontend_path):
    # In development, serve directly from the frontend folder so changes reflect immediately
    app.mount("/", StaticFiles(directory=frontend_path, html=True), name="frontend")
elif os.path.exists(static_path):
    # In production, serve from the static folder
    app.mount("/", StaticFiles(directory=static_path, html=True), name="static")
else:
    logger.warning(f"Static directory not found at {static_path} or {frontend_path}")
