"""Support workflow, durable jobs, channel metadata, and customer returns.

Revision ID: e2f5a8c1d3b7
Revises: d1e7a3c8f4b2
"""

from alembic import op
import sqlalchemy as sa

revision = "e2f5a8c1d3b7"
down_revision = "d1e7a3c8f4b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("channel", sa.String(length=24), nullable=False, server_default="web"))
    op.add_column("conversations", sa.Column("external_conversation_id", sa.String(length=255), nullable=True))
    op.create_index("ix_conversations_channel", "conversations", ["channel"])
    op.create_index("uq_conversations_channel_external_id", "conversations", ["channel", "external_conversation_id"], unique=True)
    op.add_column("messages", sa.Column("channel", sa.String(length=24), nullable=False, server_default="web"))
    op.add_column("messages", sa.Column("external_message_id", sa.String(length=255), nullable=True))
    op.create_index("uq_messages_channel_external_id", "messages", ["channel", "external_message_id"], unique=True)

    op.create_table(
        "automation_rules",
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("conditions_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("actions_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by", sa.String(length=80), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_automation_rules_tenant_name"),
    )
    op.create_index("ix_automation_rules_tenant_id", "automation_rules", ["tenant_id"])
    op.create_index("ix_automation_rules_event", "automation_rules", ["event"])

    op.create_table(
        "background_jobs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("job_type", sa.String(length=48), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="8"),
        sa.Column("run_after", sa.DateTime(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key"),
    )
    op.create_index("ix_background_jobs_tenant_id", "background_jobs", ["tenant_id"])
    op.create_index("ix_background_jobs_status", "background_jobs", ["status"])
    op.create_index("ix_background_jobs_run_after", "background_jobs", ["run_after"])
    op.create_index("ix_background_jobs_due", "background_jobs", ["status", "run_after"])

    op.create_table(
        "store_return_requests",
        sa.Column("return_id", sa.String(length=24), nullable=False),
        sa.Column("order_id", sa.String(length=16), nullable=False),
        sa.Column("active_order_id", sa.String(length=16), nullable=True),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("reviewed_by", sa.String(length=80), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["store_customers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["order_id"], ["store_orders.order_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("return_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_store_return_requests_idempotency"),
        sa.UniqueConstraint("active_order_id", name="uq_store_return_requests_active_order"),
    )
    op.create_index("ix_store_return_requests_order_id", "store_return_requests", ["order_id"])
    op.create_index("ix_store_return_requests_customer_id", "store_return_requests", ["customer_id"])
    op.create_index("ix_store_return_requests_status", "store_return_requests", ["status"])


def downgrade() -> None:
    op.drop_index("ix_store_return_requests_status", table_name="store_return_requests")
    op.drop_index("ix_store_return_requests_customer_id", table_name="store_return_requests")
    op.drop_index("ix_store_return_requests_order_id", table_name="store_return_requests")
    op.drop_table("store_return_requests")
    op.drop_index("ix_background_jobs_due", table_name="background_jobs")
    op.drop_index("ix_background_jobs_run_after", table_name="background_jobs")
    op.drop_index("ix_background_jobs_status", table_name="background_jobs")
    op.drop_index("ix_background_jobs_tenant_id", table_name="background_jobs")
    op.drop_table("background_jobs")
    op.drop_index("ix_automation_rules_event", table_name="automation_rules")
    op.drop_index("ix_automation_rules_tenant_id", table_name="automation_rules")
    op.drop_table("automation_rules")
    op.drop_index("uq_messages_channel_external_id", table_name="messages")
    op.drop_column("messages", "external_message_id")
    op.drop_column("messages", "channel")
    op.drop_index("uq_conversations_channel_external_id", table_name="conversations")
    op.drop_index("ix_conversations_channel", table_name="conversations")
    op.drop_column("conversations", "external_conversation_id")
    op.drop_column("conversations", "channel")
