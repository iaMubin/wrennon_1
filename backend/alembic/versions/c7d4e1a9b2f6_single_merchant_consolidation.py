"""Consolidate legacy Wrennon rows into the built-in single merchant.

The default tenant is the canonical tenant ID. Wrennon's old tenant row remains
inactive as an alias for already-issued links; unrelated tenant data is retained
but disabled instead of being merged or deleted.
"""
from alembic import op
import sqlalchemy as sa

revision = "c7d4e1a9b2f6"
down_revision = "b8c3f2a6d1e9"
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "conversations", "agents", "audit_logs", "knowledge_gaps",
    "system_settings", "canned_responses", "saved_views", "api_keys",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tenants" not in inspector.get_table_names():
        return

    tenant_ids = {row[0] for row in bind.execute(sa.text("SELECT id FROM tenants"))}
    if "default" not in tenant_ids:
        if "wrennon" not in tenant_ids:
            raise RuntimeError("Cannot consolidate merchants: the canonical 'default' tenant is missing.")
        import secrets
        bind.execute(
            sa.text(
                "INSERT INTO tenants (id, slug, name, public_key, is_active) "
                "VALUES ('default', 'default', 'Wrennon', :pk, :active)"
            ),
            {"pk": "wt_" + secrets.token_urlsafe(18), "active": True},
        )

    if "wrennon" in tenant_ids:
        # Preserve store credentials already attached to the legacy Wrennon row.
        columns = {c["name"] for c in inspector.get_columns("tenants")}
        credential_columns = [c for c in ("shopify_store_url", "shopify_token_enc") if c in columns]
        if credential_columns:
            for column in credential_columns:
                bind.execute(sa.text(
                    f"UPDATE tenants SET {column} = COALESCE({column}, "
                    f"(SELECT {column} FROM tenants WHERE id = 'wrennon')) WHERE id = 'default'"
                ))

        # These keys are globally unique in the schema. Keep canonical values
        # when both tenants have the same setting/shortcut.
        if "system_settings" in inspector.get_table_names():
            bind.execute(sa.text(
                "DELETE FROM system_settings WHERE tenant_id = 'wrennon' AND key IN "
                "(SELECT key FROM system_settings WHERE tenant_id = 'default')"
            ))
        if "canned_responses" in inspector.get_table_names():
            bind.execute(sa.text(
                "DELETE FROM canned_responses WHERE tenant_id = 'wrennon' AND shortcut IN "
                "(SELECT shortcut FROM canned_responses WHERE tenant_id = 'default')"
            ))

        for table in TENANT_TABLES:
            if table in inspector.get_table_names():
                bind.execute(sa.text(f"UPDATE {table} SET tenant_id = 'default' WHERE tenant_id = 'wrennon'"))

    # Keep every other merchant's records intact for audit/rollback, but make
    # them unavailable to this single-merchant application.
    bind.execute(sa.text("UPDATE tenants SET is_active = false WHERE id <> 'default'"))
    bind.execute(sa.text("UPDATE tenants SET is_active = true WHERE id = 'default'"))


def downgrade() -> None:
    raise RuntimeError(
        "This data consolidation cannot be automatically reversed. Restore a pre-migration backup instead."
    )
