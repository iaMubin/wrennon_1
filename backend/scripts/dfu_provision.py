"""Done-For-You (DFU) single-shop provisioning, preflight readiness, and verification CLI.

Usage examples:
  python scripts/dfu_provision.py --generate-secrets
  python scripts/dfu_provision.py --shop-name "Acme Apparel" --verify-backup --check
  python scripts/dfu_provision.py --strict
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys

from cryptography.fernet import Fernet
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.db.migrate import run_migrations  # noqa: E402
from app.db.models import KnowledgeArticle, SystemSetting, Team, Tenant  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.db.tenancy import DEFAULT_TENANT_ID, bind_session  # noqa: E402
from app.services.ops_backup_monitor import run_automated_backup_sync  # noqa: E402


def generate_production_secrets() -> dict[str, str]:
    return {
        "JWT_SECRET_KEY": secrets.token_hex(32),
        "SECRETS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "METRICS_TOKEN": secrets.token_urlsafe(32),
    }


def provision_shop(
    *,
    shop_name: str | None = None,
    brand_voice: str | None = None,
    create_default_team: bool = False,
    sla_minutes: int = 60,
    seed_starter_kb: bool = False,
) -> dict[str, object]:
    """Idempotently provision single-merchant shop settings, default team, and starter KB."""
    actions: list[str] = []
    with SessionLocal() as db:
        bind_session(db, DEFAULT_TENANT_ID)
        tenant = db.query(Tenant).filter(Tenant.id == DEFAULT_TENANT_ID).first()
        if not tenant:
            tenant = Tenant(
                id=DEFAULT_TENANT_ID,
                slug="default",
                name=shop_name or "Wrennon Store",
                public_key=f"pk_{secrets.token_urlsafe(12)}",
                is_active=True,
            )
            db.add(tenant)
            actions.append("created_default_tenant")
        elif shop_name and tenant.name != shop_name:
            tenant.name = shop_name
            actions.append("updated_tenant_name")

        if brand_voice:
            existing_voice = db.query(SystemSetting).filter(
                SystemSetting.tenant_id == DEFAULT_TENANT_ID, SystemSetting.key == "brand_voice"
            ).first()
            if existing_voice:
                existing_voice.value = brand_voice
                actions.append("updated_brand_voice")
            else:
                db.add(SystemSetting(tenant_id=DEFAULT_TENANT_ID, key="brand_voice", value=brand_voice))
                actions.append("created_brand_voice")

        if create_default_team:
            team = db.query(Team).filter(Team.tenant_id == DEFAULT_TENANT_ID, Team.slug == "support").first()
            if not team:
                db.add(
                    Team(
                        tenant_id=DEFAULT_TENANT_ID,
                        name="Customer Support",
                        slug="support",
                        routing_strategy="round_robin",
                        max_concurrent_per_agent=10,
                        sla_minutes_override=max(5, int(sla_minutes)),
                    )
                )
                actions.append("created_default_support_team")

        if seed_starter_kb:
            existing_count = db.query(KnowledgeArticle).filter(
                KnowledgeArticle.tenant_id == DEFAULT_TENANT_ID
            ).count()
            if existing_count == 0:
                starter_articles = [
                    (
                        "shipping-delivery",
                        "Shipping",
                        "Shipping & Delivery Times",
                        "Standard and express shipping timeframes and tracking instructions.",
                        "Orders typically process within 1-2 business days. Once shipped, tracking links are sent automatically by email.",
                    ),
                    (
                        "returns-refunds",
                        "Returns",
                        "Returns & Refunds Policy",
                        "How to return an eligible item or request a refund.",
                        f"Unused items can be returned within {settings.store_return_window_days} days of delivery for a refund to the original payment method.",
                    ),
                ]
                for slug, cat, title, summary, body_md in starter_articles:
                    db.add(
                        KnowledgeArticle(
                            tenant_id=DEFAULT_TENANT_ID,
                            slug=slug,
                            category=cat,
                            title=title,
                            summary=summary,
                            body_md=body_md,
                            is_published=True,
                            author_username=settings.agent_username,
                        )
                    )
                actions.append("seeded_starter_help_articles")

        db.commit()
    return {"tenant_id": DEFAULT_TENANT_ID, "actions": actions}


def check_infrastructure(*, verify_backup: bool = False) -> dict[str, object]:
    db_ok = False
    db_err = None
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            db_ok = True
    except Exception as exc:
        db_err = f"{type(exc).__name__}: {exc}"[:200]

    redis_mode = "memory" if settings.redis_url.startswith("memory://") else "redis"
    redis_ok = redis_mode == "memory"
    if redis_mode == "redis":
        try:
            import redis

            client = redis.from_url(settings.redis_url, socket_connect_timeout=2.0, socket_timeout=2.0)
            redis_ok = bool(client.ping())
        except Exception:
            redis_ok = False

    critical, warnings = settings.get_dfu_readiness_issues()
    backup_report = None
    if verify_backup:
        backup_report = run_automated_backup_sync(trigger="dfu_provision")
        if backup_report.get("status") != "ok":
            critical.append(f"Backup self-test failed: {backup_report.get('error')}")

    return {
        "app_env": settings.app_env,
        "run_role": settings.run_role,
        "database_ok": db_ok,
        "database_error": db_err,
        "redis_mode": redis_mode,
        "redis_ok": redis_ok,
        "storage_backend": settings.storage_backend,
        "openrouter_fallback": settings.openrouter_fallback_allowed,
        "critical_issues": critical,
        "warnings": warnings,
        "backup_report": backup_report,
        "ready_for_dfu": bool(db_ok and redis_ok and not critical),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Done-For-You Private AI Helpdesk Provisioning & Check CLI")
    parser.add_argument("--generate-secrets", action="store_true", help="Print fresh random JWT/Fernet/Metrics secrets")
    parser.add_argument("--migrate", action="store_true", help="Run advisory-locked Alembic migrations before provisioning")
    parser.add_argument("--shop-name", type=str, default=None, help="Set single-shop tenant display name")
    parser.add_argument("--brand-voice", type=str, default=None, help="Set initial AI brand voice prompt")
    parser.add_argument("--create-default-team", action="store_true", help="Create default 'support' team if missing")
    parser.add_argument("--sla-minutes", type=int, default=60, help="Default team SLA target in minutes")
    parser.add_argument("--seed-starter-kb", action="store_true", help="Seed fallback Help Center articles if none exist")
    parser.add_argument("--verify-backup", action="store_true", help="Create & integrity-check a DB backup now")
    parser.add_argument("--check", action="store_true", help="Verify DB, Redis, fallbacks, and DFU readiness")
    parser.add_argument("--strict", action="store_true", help="Exit with code 1 if any critical DFU issue exists")
    args = parser.parse_args(argv)

    if args.generate_secrets:
        print(json.dumps({"generated_secrets": generate_production_secrets()}, indent=2))
        if not (args.migrate or args.shop_name or args.brand_voice or args.create_default_team or args.seed_starter_kb or args.verify_backup or args.check):
            return 0

    if args.migrate:
        run_migrations()

    prov = None
    if any([args.shop_name, args.brand_voice, args.create_default_team, args.seed_starter_kb]):
        prov = provision_shop(
            shop_name=args.shop_name,
            brand_voice=args.brand_voice,
            create_default_team=args.create_default_team,
            sla_minutes=args.sla_minutes,
            seed_starter_kb=args.seed_starter_kb,
        )

    status = check_infrastructure(verify_backup=args.verify_backup)
    output = {"provisioning": prov, "readiness": status}
    print(json.dumps(output, indent=2))

    if args.strict and not status["ready_for_dfu"]:
        return 1
    if not status["database_ok"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
