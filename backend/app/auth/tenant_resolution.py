"""Resolve which tenant a public (unauthenticated) caller belongs to."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Tenant
from app.db.tenancy import DEFAULT_TENANT_ID

TENANT_KEY_HEADER = "X-Wrennon-Tenant-Key"
TENANT_KEY_HEADER_ALT = "X-Tenant-Key"


def resolve_public_tenant(db: Session, tenant_key: str | None) -> str:
    """Tenant id for a storefront widget / help-center call.

    The tenant registry is global metadata, so it is queried without a tenant
    filter. A supplied key must match an active merchant; default routing only
    applies when the caller omits a key.
    """
    if tenant_key:
        cleaned_key = tenant_key[:80].strip()
        legacy_wrennon_key = cleaned_key == "wt_wrennon_live"
        legacy_northbound_keys = {"wt_northbound_goods_live", "wt_FqFSCFoNtM9ouBvwODdypNYq"}
        if settings.enforce_single_merchant and cleaned_key in legacy_northbound_keys:
            raise HTTPException(status_code=403, detail="This installation serves one merchant.")

        def _for_this_install(tenant_id: str, active: bool) -> str:
            if tenant_id == "wrennon":
                canonical = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id=DEFAULT_TENANT_ID).first()
                if not canonical or not canonical.is_active:
                    raise HTTPException(status_code=403, detail="Merchant is inactive")
                return DEFAULT_TENANT_ID
            if settings.enforce_single_merchant:
                if tenant_id != DEFAULT_TENANT_ID:
                    raise HTTPException(status_code=403, detail="This installation serves one merchant.")
                canonical = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id=DEFAULT_TENANT_ID).first()
                if not canonical or not canonical.is_active:
                    raise HTTPException(status_code=403, detail="Merchant is inactive")
                return DEFAULT_TENANT_ID
            if not active:
                raise HTTPException(status_code=403, detail="Inactive store")
            return tenant_id

        tenant = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(public_key=cleaned_key).first()
        if not tenant and cleaned_key in legacy_northbound_keys:
            tenant = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id="northbound-goods").first()
        elif not tenant and legacy_wrennon_key:
            tenant = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id="wrennon").first()
        if tenant:
            return _for_this_install(tenant.id, bool(tenant.is_active))
        if legacy_wrennon_key:
            canonical = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id=DEFAULT_TENANT_ID).first()
            if canonical and canonical.is_active:
                return DEFAULT_TENANT_ID
        # A supplied key must match; ALLOW_DEFAULT_TENANT only applies when no key is sent.
        if not tenant:
            raise HTTPException(status_code=403, detail="Unknown or inactive store")

    if not settings.allow_default_tenant:
        raise HTTPException(status_code=400, detail=f"Missing {TENANT_KEY_HEADER_ALT}")
    default_tenant = db.query(Tenant).execution_options(skip_tenant_filter=True).filter_by(id=DEFAULT_TENANT_ID).first()
    if default_tenant and not default_tenant.is_active:
        raise HTTPException(status_code=403, detail="Merchant is inactive")
    return DEFAULT_TENANT_ID
