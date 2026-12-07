"""Persist provider usage without storing prompts or customer identifiers."""
from alembic import op
import sqlalchemy as sa

revision = "d1e7a3c8f4b2"
down_revision = "c7d4e1a9b2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_usage_records",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("purpose", sa.String(length=48), nullable=False, server_default="assistant"),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=True),
        sa.Column("error_type", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_llm_usage_records_request_id", "llm_usage_records", ["request_id"])
    op.create_index("ix_llm_usage_records_model", "llm_usage_records", ["model"])
    op.create_index("ix_llm_usage_records_status", "llm_usage_records", ["status"])
    op.create_index("ix_llm_usage_records_created_at", "llm_usage_records", ["created_at"])
    op.create_index("ix_llm_usage_created_model", "llm_usage_records", ["created_at", "model"])
    op.create_index("ix_llm_usage_status_created", "llm_usage_records", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_llm_usage_status_created", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_created_model", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_created_at", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_status", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_model", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_request_id", table_name="llm_usage_records")
    op.drop_table("llm_usage_records")
