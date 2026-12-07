from app.config import env_value, settings
from .base import EcommerceProvider, CRMProvider
from .external_store import ExternalStoreProvider
from .mock_provider import MockEcommerceProvider, MockCRMProvider
from .shopify import ShopifyProvider
from .zendesk import ZendeskProvider

USE_MOCK = settings.use_mock_integrations if settings.use_mock_integrations is not None else settings.app_env != "production"

class UnconfiguredEcommerceProvider(EcommerceProvider):
    """A tenant with no commerce integration. Answers "nothing found" to every
    lookup; it must NEVER fall back to another tenant's (e.g. the default
    tenant's) store credentials."""

    requires_verification = True

    def get_order_status(self, *a, **k):
        return None

    def get_order_by_email(self, *a, **k):
        return None

    def get_customer_info(self, *a, **k):
        return None

    def process_refund(self, *a, **k):
        return {"success": False, "message": "No commerce integration is configured for this store."}

    def update_subscription(self, *a, **k):
        return {"success": False, "message": "No commerce integration is configured for this store."}

    def recommend_product(self, *a, **k):
        return []

    def track_purchase(self, *a, **k):
        return {"success": False}


class UnconfiguredCRMProvider(CRMProvider):
    def create_support_ticket(self, *a, **k):
        return {"ticket_id": None, "status": "unconfigured"}

    def reopen_support_ticket(self, ticket_id: str, conversation_summary: str):
        return {"ticket_id": None, "status": "unconfigured"}


_provider_cache: dict[str, tuple[float, EcommerceProvider]] = {}
_PROVIDER_TTL = 300.0


def invalidate_provider_cache(tenant_id: str | None = None) -> None:
    if tenant_id is None:
        _provider_cache.clear()
    else:
        _provider_cache.pop(tenant_id, None)


def get_ecommerce_provider(tenant_id: str | None = None) -> EcommerceProvider:
    """Commerce provider for *tenant_id*.

    * default tenant (or None): behaves exactly as before (mock, or Shopify from env);
    * any other tenant: its own Shopify credentials from the tenants table
      (decrypted), or an UnconfiguredEcommerceProvider.
    """
    from app.db.tenancy import DEFAULT_TENANT_ID

    tid = tenant_id or DEFAULT_TENANT_ID
    if tid == DEFAULT_TENANT_ID:
        return _default_ecommerce_provider()
    import time
    hit = _provider_cache.get(tid)
    if hit and time.monotonic() - hit[0] < _PROVIDER_TTL:
        return hit[1]

    from app.db.models import Tenant
    from app.db.session import SessionLocal
    from app.security.secrets_box import SecretsUnavailable, decrypt

    with SessionLocal() as db:   # unscoped on purpose: tenants is not a tenant-owned table
        tenant = db.get(Tenant, tid)
        provider: EcommerceProvider = UnconfiguredEcommerceProvider()
        if tenant and tenant.is_active and getattr(tenant, "store_api_url", None) and getattr(tenant, "store_api_secret_enc", None):
            try:
                pub = settings.external_store_public_url or tenant.store_api_url
                provider = ExternalStoreProvider(tenant.store_api_url, decrypt(tenant.store_api_secret_enc), public_store_url=pub)
            except (SecretsUnavailable, ValueError):
                provider = UnconfiguredEcommerceProvider()
        elif tenant and tenant.is_active and tenant.shopify_store_url and tenant.shopify_token_enc:
            try:
                provider = ShopifyProvider(decrypt(tenant.shopify_token_enc), tenant.shopify_store_url,
                                           api_version=settings.shopify_api_version or None)
            except SecretsUnavailable:
                provider = UnconfiguredEcommerceProvider()
        # A tenant with no credentials must never inherit the default store or
        # demo catalog. Mock data is still tenant data, so fail closed here too.
    _provider_cache[tid] = (time.monotonic(), provider)
    return provider


def _default_ecommerce_provider() -> EcommerceProvider:
    if external_store_enabled():
        url = env_value("EXTERNAL_STORE_URL", settings.external_store_url or "")
        secret = env_value("EXTERNAL_STORE_SECRET", settings.external_store_secret or "")
        if url and secret:
            return ExternalStoreProvider(
                url,
                secret,
                public_store_url=env_value("STORE_PUBLIC_URL", settings.store_public_url or "") or settings.external_store_public_url or url,
            )
    # The built-in storefront database is single-merchant (its tables have no
    # tenant_id), so it only ever backs the DEFAULT tenant.
    if store_db_enabled():
        from .store_db import StoreDBProvider  # storefront database (see app/db/store_models.py)
        return StoreDBProvider()
    if USE_MOCK:
        return MockEcommerceProvider()

    api_key = env_value("SHOPIFY_API_KEY", settings.shopify_api_key or "")
    store_url = env_value("SHOPIFY_STORE_URL", settings.shopify_store_url or "")
    if not api_key or not store_url:
        raise RuntimeError(
            "USE_MOCK_INTEGRATIONS=false requires SHOPIFY_API_KEY (Admin API access token) "
            "and SHOPIFY_STORE_URL (e.g. your-store.myshopify.com)."
        )
    api_version = env_value("SHOPIFY_API_VERSION", settings.shopify_api_version or "")
    return ShopifyProvider(api_key, store_url, api_version=api_version or None)


def get_crm_provider(tenant_id: str | None = None) -> CRMProvider:
    from app.db.tenancy import DEFAULT_TENANT_ID

    if USE_MOCK:
        return MockCRMProvider()
    if tenant_id and tenant_id != DEFAULT_TENANT_ID:
        # Process-wide Zendesk credentials must never be presented as a ticket
        # for a different merchant.
        return UnconfiguredCRMProvider()
    
    api_token = settings.zendesk_api_token or ""
    subdomain = settings.zendesk_subdomain or ""
    email = settings.zendesk_email or ""
    return ZendeskProvider(api_token, subdomain, email)

def store_db_enabled():
    return env_value("ECOMMERCE_PROVIDER", settings.ecommerce_provider).strip().lower() == "store_db"


def external_store_enabled():
    if env_value("ECOMMERCE_PROVIDER", settings.ecommerce_provider).strip().lower() == "external_store":
        return True
    url = env_value("EXTERNAL_STORE_URL", settings.external_store_url or "")
    secret = env_value("EXTERNAL_STORE_SECRET", settings.external_store_secret or "")
    return bool(url and secret)
