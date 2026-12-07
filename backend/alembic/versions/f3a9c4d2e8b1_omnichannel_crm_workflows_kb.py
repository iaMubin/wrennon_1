"""Add omnichannel, CRM, workflow rules, webhooks, custom AI tools, KB sources & articles, call logs, mentions, and AI turn traces.

Revision ID: f3a9c4d2e8b1
Revises: e2f5a8c1d3b7
Create Date: 2026-12-07 17:10:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "f3a9c4d2e8b1"
down_revision = "e2f5a8c1d3b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("domain", sa.String(length=255), nullable=True))
    op.add_column("tenants", sa.Column("ai_config", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
    op.add_column("tenants", sa.Column("store_api_url", sa.String(length=500), nullable=True))
    op.add_column("tenants", sa.Column("store_api_secret_enc", sa.Text(), nullable=True))

    op.create_table(
        "knowledge_sources",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("doc_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("file_path", sa.String(length=500), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="queued"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("doc_id"),
    )
    op.create_index("ix_knowledge_sources_doc_id", "knowledge_sources", ["doc_id"])
    op.create_index("ix_knowledge_sources_tenant_id", "knowledge_sources", ["tenant_id"])
    op.create_index("ix_knowledge_sources_status", "knowledge_sources", ["status"])

    op.create_table(
        "usage_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("tokens_in", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_usage_logs_tenant_id", "usage_logs", ["tenant_id"])
    op.create_index("ix_usage_logs_session_id", "usage_logs", ["session_id"])
    op.create_index("ix_usage_logs_created_at", "usage_logs", ["created_at"])

    op.create_table(
        "ai_turn_traces",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False, server_default="web"),
        sa.Column("actor_type", sa.String(length=24), nullable=False, server_default="ai_turn"),
        sa.Column("agent_username", sa.String(length=120), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("phase1_db_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("manager_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("tools_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("rag_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("final_reply_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("phase3_db_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("total_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("tool_calls_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tool_names_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("cache_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("outcome", sa.String(length=32), nullable=False, server_default="ok"),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ai_turn_traces_tenant_id", "ai_turn_traces", ["tenant_id"])
    op.create_index("ix_ai_turn_traces_session_id", "ai_turn_traces", ["session_id"])
    op.create_index("ix_ai_turn_traces_channel", "ai_turn_traces", ["channel"])
    op.create_index("ix_ai_turn_traces_actor_type", "ai_turn_traces", ["actor_type"])
    op.create_index("ix_ai_turn_traces_agent_username", "ai_turn_traces", ["agent_username"])
    op.create_index("ix_ai_turn_traces_model", "ai_turn_traces", ["model"])
    op.create_index("ix_ai_turn_traces_trace_id", "ai_turn_traces", ["trace_id"])
    op.create_index("ix_ai_turn_traces_created_at", "ai_turn_traces", ["created_at"])

    op.create_table(
        "customer_profile_meta",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("tags_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("notes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "email", name="uq_customer_profile_meta_tenant_email"),
    )
    op.create_index("ix_customer_profile_meta_tenant_id", "customer_profile_meta", ["tenant_id"])
    op.create_index("ix_customer_profile_meta_email", "customer_profile_meta", ["email"])

    op.create_table(
        "tenant_analytics",
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("total_tickets", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("resolved_by_ai", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("handed_off_to_human", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("revenue_generated", sa.Float(), nullable=False, server_default="0"),
        sa.Column("upsell_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("intents_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("sentiments_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("tenant_id"),
    )

    op.create_table(
        "crm_companies",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=True),
        sa.Column("industry", sa.String(length=120), nullable=True),
        sa.Column("tier", sa.String(length=32), nullable=False, server_default="standard"),
        sa.Column("arr", sa.Float(), nullable=False, server_default="0"),
        sa.Column("owner_agent", sa.String(), nullable=True),
        sa.Column("custom_fields_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "domain", name="uq_crm_companies_tenant_domain"),
    )
    op.create_index("ix_crm_companies_tenant_id", "crm_companies", ["tenant_id"])
    op.create_index("ix_crm_companies_domain", "crm_companies", ["domain"])

    op.create_table(
        "contacts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("company_id", sa.String(), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("phone", sa.String(length=40), nullable=True),
        sa.Column("full_name", sa.String(length=200), nullable=True),
        sa.Column("avatar_url", sa.String(length=500), nullable=True),
        sa.Column("locale", sa.String(length=24), nullable=True),
        sa.Column("tags_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("custom_fields_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("lifetime_value", sa.Float(), nullable=False, server_default="0"),
        sa.Column("orders_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["company_id"], ["crm_companies.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_contacts_tenant_id", "contacts", ["tenant_id"])
    op.create_index("ix_contacts_company_id", "contacts", ["company_id"])
    op.create_index("ix_contacts_email", "contacts", ["email"])
    op.create_index("ix_contacts_phone", "contacts", ["phone"])

    op.create_table(
        "contact_identities",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("contact_id", sa.String(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "channel", "external_id", name="uq_contact_identity_tenant_chan_ext"),
    )
    op.create_index("ix_contact_identities_tenant_id", "contact_identities", ["tenant_id"])
    op.create_index("ix_contact_identities_contact_id", "contact_identities", ["contact_id"])
    op.create_index("ix_contact_identities_channel", "contact_identities", ["channel"])
    op.create_index("ix_contact_identities_external_id", "contact_identities", ["external_id"])

    op.create_table(
        "teams",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("routing_strategy", sa.String(length=32), nullable=False, server_default="round_robin"),
        sa.Column("max_concurrent_per_agent", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("sla_minutes_override", sa.Integer(), nullable=True),
        sa.Column("round_robin_cursor", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_team_tenant_slug"),
    )
    op.create_index("ix_teams_tenant_id", "teams", ["tenant_id"])
    op.create_index("ix_teams_slug", "teams", ["slug"])

    op.create_table(
        "team_members",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("team_id", sa.String(), nullable=False),
        sa.Column("agent_username", sa.String(length=120), nullable=False),
        sa.Column("skills_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("is_available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("team_id", "agent_username", name="uq_team_member_team_agent"),
    )
    op.create_index("ix_team_members_tenant_id", "team_members", ["tenant_id"])
    op.create_index("ix_team_members_team_id", "team_members", ["team_id"])
    op.create_index("ix_team_members_agent_username", "team_members", ["agent_username"])

    op.create_table(
        "crm_deals",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("company_id", sa.String(), nullable=True),
        sa.Column("contact_id", sa.String(), nullable=True),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False, server_default="lead"),
        sa.Column("amount", sa.Float(), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="USD"),
        sa.Column("assigned_agent", sa.String(), nullable=True),
        sa.Column("attributed_order_id", sa.String(length=64), nullable=True),
        sa.Column("attribution_source", sa.String(length=64), nullable=True),
        sa.Column("expected_close_at", sa.DateTime(), nullable=True),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["company_id"], ["crm_companies.id"]),
        sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"]),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_crm_deals_tenant_id", "crm_deals", ["tenant_id"])
    op.create_index("ix_crm_deals_company_id", "crm_deals", ["company_id"])
    op.create_index("ix_crm_deals_contact_id", "crm_deals", ["contact_id"])
    op.create_index("ix_crm_deals_conversation_id", "crm_deals", ["conversation_id"])
    op.create_index("ix_crm_deals_stage", "crm_deals", ["stage"])

    op.create_table(
        "crm_tasks",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("contact_id", sa.String(), nullable=True),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("deal_id", sa.String(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="open"),
        sa.Column("priority", sa.String(length=24), nullable=False, server_default="normal"),
        sa.Column("assigned_agent", sa.String(), nullable=True),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"]),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"]),
        sa.ForeignKeyConstraint(["deal_id"], ["crm_deals.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_crm_tasks_tenant_id", "crm_tasks", ["tenant_id"])
    op.create_index("ix_crm_tasks_contact_id", "crm_tasks", ["contact_id"])
    op.create_index("ix_crm_tasks_conversation_id", "crm_tasks", ["conversation_id"])
    op.create_index("ix_crm_tasks_deal_id", "crm_tasks", ["deal_id"])
    op.create_index("ix_crm_tasks_status", "crm_tasks", ["status"])
    op.create_index("ix_crm_tasks_assigned_agent", "crm_tasks", ["assigned_agent"])
    op.create_index("ix_crm_tasks_due_at", "crm_tasks", ["due_at"])

    op.create_table(
        "custom_field_definitions",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("field_key", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("field_type", sa.String(length=24), nullable=False, server_default="text"),
        sa.Column("options_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "entity_type", "field_key", name="uq_custom_field_tenant_entity_key"),
    )
    op.create_index("ix_custom_field_definitions_tenant_id", "custom_field_definitions", ["tenant_id"])
    op.create_index("ix_custom_field_definitions_entity_type", "custom_field_definitions", ["entity_type"])

    op.create_table(
        "channel_accounts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("address_or_id", sa.String(length=255), nullable=False),
        sa.Column("config_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("credentials_enc", sa.Text(), nullable=True),
        sa.Column("webhook_secret_enc", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "channel", "address_or_id", name="uq_channel_account_tenant_chan_addr"),
    )
    op.create_index("ix_channel_accounts_tenant_id", "channel_accounts", ["tenant_id"])
    op.create_index("ix_channel_accounts_channel", "channel_accounts", ["channel"])
    op.create_index("ix_channel_accounts_address_or_id", "channel_accounts", ["address_or_id"])

    op.create_table(
        "workflow_rules",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("trigger_event", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("priority_order", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("conditions_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("actions_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("execution_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_executed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_workflow_rules_tenant_id", "workflow_rules", ["tenant_id"])
    op.create_index("ix_workflow_rules_trigger_event", "workflow_rules", ["trigger_event"])
    op.create_index("ix_workflow_rules_is_active", "workflow_rules", ["is_active"])

    op.create_table(
        "webhook_endpoints",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("events_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("signing_secret_enc", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_webhook_endpoints_tenant_id", "webhook_endpoints", ["tenant_id"])

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("endpoint_id", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["endpoint_id"], ["webhook_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_webhook_deliveries_tenant_id", "webhook_deliveries", ["tenant_id"])
    op.create_index("ix_webhook_deliveries_endpoint_id", "webhook_deliveries", ["endpoint_id"])
    op.create_index("ix_webhook_deliveries_event_type", "webhook_deliveries", ["event_type"])
    op.create_index("ix_webhook_deliveries_event_id", "webhook_deliveries", ["event_id"])
    op.create_index("ix_webhook_deliveries_status", "webhook_deliveries", ["status"])
    op.create_index("ix_webhook_deliveries_next_retry_at", "webhook_deliveries", ["next_retry_at"])
    op.create_index("ix_webhook_deliveries_created_at", "webhook_deliveries", ["created_at"])

    op.create_table(
        "ai_custom_tools",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("parameters_schema_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("endpoint_url", sa.String(length=500), nullable=False),
        sa.Column("http_method", sa.String(length=12), nullable=False, server_default="POST"),
        sa.Column("headers_enc", sa.Text(), nullable=True),
        sa.Column("requires_confirmation", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("execution_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_ai_custom_tools_tenant_name"),
    )
    op.create_index("ix_ai_custom_tools_tenant_id", "ai_custom_tools", ["tenant_id"])
    op.create_index("ix_ai_custom_tools_name", "ai_custom_tools", ["name"])
    op.create_index("ix_ai_custom_tools_is_active", "ai_custom_tools", ["is_active"])

    op.create_table(
        "knowledge_articles",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("category", sa.String(length=80), nullable=False, server_default="General"),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("summary", sa.String(length=500), nullable=True),
        sa.Column("body_md", sa.Text(), nullable=False),
        sa.Column("is_published", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("view_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("helpful_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("author_username", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_knowledge_articles_tenant_slug"),
    )
    op.create_index("ix_knowledge_articles_tenant_id", "knowledge_articles", ["tenant_id"])
    op.create_index("ix_knowledge_articles_slug", "knowledge_articles", ["slug"])
    op.create_index("ix_knowledge_articles_category", "knowledge_articles", ["category"])
    op.create_index("ix_knowledge_articles_is_published", "knowledge_articles", ["is_published"])

    op.create_table(
        "call_logs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("contact_id", sa.String(), nullable=True),
        sa.Column("direction", sa.String(length=16), nullable=False, server_default="inbound"),
        sa.Column("from_number", sa.String(length=40), nullable=False),
        sa.Column("to_number", sa.String(length=40), nullable=True),
        sa.Column("external_call_sid", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="completed"),
        sa.Column("duration_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("recording_url", sa.String(length=500), nullable=True),
        sa.Column("transcript_text", sa.Text(), nullable=True),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"]),
        sa.ForeignKeyConstraint(["contact_id"], ["contacts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_call_logs_tenant_id", "call_logs", ["tenant_id"])
    op.create_index("ix_call_logs_conversation_id", "call_logs", ["conversation_id"])
    op.create_index("ix_call_logs_contact_id", "call_logs", ["contact_id"])
    op.create_index("ix_call_logs_external_call_sid", "call_logs", ["external_call_sid"])
    op.create_index("ix_call_logs_created_at", "call_logs", ["created_at"])

    op.create_table(
        "agent_mentions",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("mentioned_username", sa.String(length=120), nullable=False),
        sa.Column("author_username", sa.String(length=120), nullable=False),
        sa.Column("conversation_session_id", sa.String(length=64), nullable=False),
        sa.Column("message_id", sa.String(), nullable=True),
        sa.Column("snippet", sa.String(length=400), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_mentions_tenant_id", "agent_mentions", ["tenant_id"])
    op.create_index("ix_agent_mentions_mentioned_username", "agent_mentions", ["mentioned_username"])
    op.create_index("ix_agent_mentions_conversation_session_id", "agent_mentions", ["conversation_session_id"])
    op.create_index("ix_agent_mentions_is_read", "agent_mentions", ["is_read"])
    op.create_index("ix_agent_mentions_created_at", "agent_mentions", ["created_at"])

    op.add_column("conversations", sa.Column("external_thread_id", sa.String(length=255), nullable=True))
    op.add_column("conversations", sa.Column("subject", sa.String(length=500), nullable=True))
    op.add_column("conversations", sa.Column("contact_id", sa.String(), nullable=True))
    op.add_column("conversations", sa.Column("team_id", sa.String(), nullable=True))
    op.add_column("conversations", sa.Column("sla_due_at", sa.DateTime(), nullable=True))
    op.add_column("conversations", sa.Column("sla_breached_at", sa.DateTime(), nullable=True))
    op.create_index("ix_conversations_external_thread_id", "conversations", ["external_thread_id"])
    op.create_index("ix_conversations_contact_id", "conversations", ["contact_id"])
    op.create_index("ix_conversations_team_id", "conversations", ["team_id"])
    op.create_index("ix_conversations_sla_due_at", "conversations", ["sla_due_at"])

    op.add_column("messages", sa.Column("metadata_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))


def downgrade() -> None:
    op.drop_column("messages", "metadata_json")

    op.drop_index("ix_conversations_sla_due_at", table_name="conversations")
    op.drop_index("ix_conversations_team_id", table_name="conversations")
    op.drop_index("ix_conversations_contact_id", table_name="conversations")
    op.drop_index("ix_conversations_external_thread_id", table_name="conversations")
    op.drop_column("conversations", "sla_breached_at")
    op.drop_column("conversations", "sla_due_at")
    op.drop_column("conversations", "team_id")
    op.drop_column("conversations", "contact_id")
    op.drop_column("conversations", "subject")
    op.drop_column("conversations", "external_thread_id")

    for tbl in (
        "agent_mentions",
        "call_logs",
        "knowledge_articles",
        "ai_custom_tools",
        "webhook_deliveries",
        "webhook_endpoints",
        "workflow_rules",
        "channel_accounts",
        "custom_field_definitions",
        "crm_tasks",
        "crm_deals",
        "team_members",
        "teams",
        "contact_identities",
        "contacts",
        "crm_companies",
        "tenant_analytics",
        "customer_profile_meta",
        "ai_turn_traces",
        "usage_logs",
        "knowledge_sources",
    ):
        op.drop_table(tbl)

    op.drop_column("tenants", "store_api_secret_enc")
    op.drop_column("tenants", "store_api_url")
    op.drop_column("tenants", "ai_config")
    op.drop_column("tenants", "domain")
