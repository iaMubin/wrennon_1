"""
Database models for persistent conversation storage.

Replaces the in-memory SESSION_STORE (app/api/chat.py) with real,
durable storage. Two tables:

- Conversation: one row per chat session. Tracks handoff/resolved state.
- Message: one row per message, linked to a conversation.

Using SQLAlchemy's ORM (not raw SQL) means the eventual move from
SQLite to PostgreSQL is mostly a one-line change in db/session.py —
these model definitions don't need to change.
"""

from __future__ import annotations

import datetime
import json
import uuid

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, func, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


from app.db.tenancy import DEFAULT_TENANT_ID, TENANT_MODELS  # noqa: E402


class Base(DeclarativeBase):
    pass


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _generate_short_id() -> str:
    return f"CUST-{uuid.uuid4().hex[:6].upper()}"


class Tenant(Base):
    """One merchant. Credentials are stored encrypted (see app.security.secrets_box)."""

    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    slug: Mapped[str] = mapped_column(String, unique=True, index=True)
    name: Mapped[str] = mapped_column(String)
    # Public, non-secret identifier the storefront widget sends to pick its tenant.
    public_key: Mapped[str] = mapped_column(String, unique=True, index=True)
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ai_config: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    shopify_store_url: Mapped[str | None] = mapped_column(String, nullable=True)
    shopify_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    store_api_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    store_api_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def vector_namespace(self) -> str:
        return "" if self.id == DEFAULT_TENANT_ID else f"t_{self.id}"

    @property
    def pinecone_namespace(self) -> str:
        return self.vector_namespace


class Conversation(Base):
    __tablename__ = "conversations"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    __table_args__ = (
        # "needs attention" / open-ticket queues filter on these and sort by updated_at
        Index("ix_conversations_queue", "resolved", "handoff_active", "updated_at"),
        Index("ix_conversations_assigned_agent", "assigned_agent"),
        Index("uq_conversations_channel_external_id", "channel", "external_conversation_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    session_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    channel: Mapped[str] = mapped_column(String(24), default="web", server_default="web", index=True)
    external_conversation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    customer_email: Mapped[str | None] = mapped_column(String, nullable=True)
    short_id: Mapped[str] = mapped_column(String, default=_generate_short_id)

    # --- Handoff / resolution tracking ---
    # handoff_active: True the moment the AI escalates. Stays True until
    # an agent explicitly resolves it — this is the field that decides
    # whether the conversation shows up in the agent widget's "needs
    # attention" section (see Mubin's decision: stays there until agent
    # marks resolved, NOT until agent just replies once).
    handoff_active: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    reopen_count: Mapped[int] = mapped_column(Integer, default=0)
    handled_by: Mapped[str | None] = mapped_column(String, nullable=True)
    handoff_ticket_id: Mapped[str | None] = mapped_column(String, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    sentiment: Mapped[str | None] = mapped_column(String, nullable=True)
    intent_category: Mapped[str | None] = mapped_column(String, nullable=True)
    language: Mapped[str | None] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )

    # --- Conversation State ---
    active_topic: Mapped[str | None] = mapped_column(String, nullable=True)
    last_order_id: Mapped[str | None] = mapped_column(String, nullable=True)
    turn_count: Mapped[int] = mapped_column(Integer, default=0)

    # --- Ticket properties (agent-facing triage metadata) ---
    # priority: "low" | "normal" | "high" | "urgent" — agent-set, drives
    # the priority badge in the dashboard. Distinct from `sentiment`
    # (AI-inferred) and `handoff_active`/`resolved` (workflow state).
    priority: Mapped[str] = mapped_column(String, default="normal", server_default="normal")
    # tags: JSON-encoded list of strings, e.g. '["vip","refund-dispute"]'.
    # Stored as Text rather than a separate table — ticket tags here are
    # simple labels, not a shared/managed taxonomy. Always read via
    # json.loads with a [] fallback.
    tags: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    # assigned_agent: the *owning* agent's username, distinct from
    # `handled_by` (set automatically on resolve) — this is an explicit,
    # agent-facing "who owns this ticket" assignment editable at any time,
    # independent of resolution state.
    assigned_agent: Mapped[str | None] = mapped_column(String, nullable=True)
    merged_into_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id"), nullable=True)

    # --- Omnichannel, CRM, Routing & SLA ---
    external_thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    subject: Mapped[str | None] = mapped_column(String(500), nullable=True)
    contact_id: Mapped[str | None] = mapped_column(String, ForeignKey("contacts.id"), nullable=True, index=True)
    team_id: Mapped[str | None] = mapped_column(String, ForeignKey("teams.id"), nullable=True, index=True)
    sla_due_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    sla_breached_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", order_by="Message.created_at"
    )
    csat_response: Mapped["CSATResponse | None"] = relationship(viewonly=True, uselist=False)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        # history loads fetch one conversation's messages in time order
        Index("ix_messages_conversation_created", "conversation_id", "created_at"),
        Index("uq_messages_channel_external_id", "channel", "external_message_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)

    # "human" = customer typed this. "ai" = bot generated this.
    # "agent" = a human support agent typed this. Kept distinct in storage.
    sender: Mapped[str] = mapped_column(String)
    content: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(24), default="web", server_default="web")
    external_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    author_username: Mapped[str | None] = mapped_column(String, nullable=True)
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class LLMUsageRecord(Base):
    """Privacy-safe provider usage telemetry. Prompts and customer identifiers are never stored."""

    __tablename__ = "llm_usage_records"
    __table_args__ = (
        Index("ix_llm_usage_created_model", "created_at", "model"),
        Index("ix_llm_usage_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(120), index=True)
    purpose: Mapped[str] = mapped_column(String(48), default="assistant")
    status: Mapped[str] = mapped_column(String(16), index=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer)
    estimated_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class AutomationRule(Base):
    """Merchant-configured, bounded support workflow; actions are allowlisted in the service."""

    __tablename__ = "automation_rules"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_automation_rules_tenant_name"),)

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID,
                                            server_default=DEFAULT_TENANT_ID, index=True)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String(100))
    event: Mapped[str] = mapped_column(String(32), index=True)
    conditions_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    actions_json: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))


class BackgroundJob(Base):
    """Durable outbox job with idempotency, bounded retries, and a worker lease."""

    __tablename__ = "background_jobs"
    __table_args__ = (Index("ix_background_jobs_due", "status", "run_after"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID,
                                            server_default=DEFAULT_TENANT_ID, index=True)
    job_type: Mapped[str] = mapped_column(String(48))
    payload_json: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str] = mapped_column(String(255), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=8, server_default="8")
    run_after: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True)
    lease_expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))

class Agent(Base):
    __tablename__ = "agents"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    employee_id: Mapped[str | None] = mapped_column(String, unique=True, index=True, nullable=True)
    full_name: Mapped[str | None] = mapped_column(String, nullable=True)
    username: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String, default="agent")
    dp_url: Mapped[str | None] = mapped_column(String, nullable=True)
    totp_secret: Mapped[str | None] = mapped_column(String, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
    permissions: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    suggestions_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # Bumped whenever the password changes (or the account needs its
    # sessions force-revoked). The JWT carries the token_version that was
    # current when it was issued ("tv" claim); get_current_agent rejects
    # any token whose "tv" doesn't match the current value. Replaces an
    # earlier approach that embedded a fragment of the password hash
    # itself into the JWT payload — JWTs are signed, not encrypted, so
    # that fragment was readable by anyone holding the token. A plain
    # counter carries no information about the password at all.

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )

    def has_permission(self, permission_name: str) -> bool:
        if self.role == "admin":
            return True
            
        import json
        try:
            perms = json.loads(self.permissions)
        except Exception:
            perms = []
            
        if not perms:
            # Fallback for backwards compatibility with existing rows that haven't been updated
            if self.role == "manager":
                perms = ["manage_agents", "view_analytics", "manage_canned_responses", "manage_api_keys", "view_all_conversations", "view_customers", "manage_automations", "manage_store_returns"]  # manager account access; manager administration remains explicit-grant only
            else:
                perms = []
                
        return permission_name in perms


class AuditLog(Base):
    __tablename__ = "audit_logs"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    actor_username: Mapped[str] = mapped_column(String, index=True)
    action: Mapped[str] = mapped_column(String)  # e.g., "login", "create_agent", "delete_agent", "reset_password"
    target_username: Mapped[str | None] = mapped_column(String, nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class KnowledgeGap(Base):
    __tablename__ = "knowledge_gaps"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)
    question: Mapped[str] = mapped_column(Text)
    draft_article: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending, approved, rejected, unpublished
    # Four-eyes record: who published which exact text. published_text is what
    # was indexed (the reviewer may edit the draft), draft_article stays as drafted.
    reviewed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    published_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class AnalyticsScorecard(Base):
    __tablename__ = "analytics_scorecards"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), unique=True)
    empathy_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    accuracy_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolution_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    csat_prediction: Mapped[int | None] = mapped_column(Integer, nullable=True)
    feedback_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class CSATResponse(Base):
    __tablename__ = "csat_responses"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    # unique: one real customer rating per conversation — this is the actual
    # submitted score, distinct from AnalyticsScorecard.csat_prediction
    # (an internal AI guess used for QA before the customer ever responds).
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), unique=True)
    rating: Mapped[int] = mapped_column(Integer)  # 1-5
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class SystemSetting(Base):
    __tablename__ = "system_settings"
    __table_args__ = (UniqueConstraint("tenant_id", "key", name="uq_system_settings_tenant_key"),)

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    key: Mapped[str] = mapped_column(String, index=True)
    value: Mapped[str] = mapped_column(Text)

    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )

class CannedResponse(Base):
    __tablename__ = "canned_responses"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    shortcut: Mapped[str] = mapped_column(String, unique=True)  # e.g., "/refund"
    title: Mapped[str] = mapped_column(String)                  # Dropdown description
    body: Mapped[str] = mapped_column(Text)                     # Actual text inserted
    created_by: Mapped[str] = mapped_column(String)             # Username of the creator
    
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )

class SavedView(Base):
    __tablename__ = "saved_views"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    agent_username: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    filter_json: Mapped[str] = mapped_column(Text)

    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    key_hash: Mapped[str] = mapped_column(String, nullable=False)
    prefix: Mapped[str] = mapped_column(String, nullable=False)  # Store prefix (e.g. wk_live_abcd...) to identify the key
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by_username: Mapped[str] = mapped_column(String, ForeignKey("agents.username"))
    # Least privilege: a key can only do what its scopes say (see API_KEY_SCOPES).
    scopes: Mapped[str] = mapped_column(Text, default='["conversations:read"]')
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String, nullable=True)

    @property
    def scope_list(self) -> list[str]:
        try:
            v = json.loads(self.scopes or "[]")
            return v if isinstance(v, list) else []
        except ValueError:
            return []


class RevokedSession(Base):
    """Deny-list for customer session tokens. A row means "tokens minted for this
    session_id are no longer accepted" (agent-initiated revoke, GDPR erase, abuse).
    Customer tokens are stateless JWTs valid for up to 72h, so without this there
    was no way to cut one off."""

    __tablename__ = "revoked_sessions"

    session_id: Mapped[str] = mapped_column(String, primary_key=True)
    revoked_by: Mapped[str | None] = mapped_column(String, nullable=True)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    revoked_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class KnowledgeSource(Base):
    """Queued / ingested KB documents processed asynchronously by BackgroundJob outbox."""

    __tablename__ = "knowledge_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    title: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default="queued", server_default="queued", index=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class UsageLog(Base):
    """Per-request LLM token usage ledger scoped by tenant."""

    __tablename__ = "usage_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class AiTurnTrace(Base):
    """Per-turn AI/Copilot observability trace: tokens, USD cost, agent ownership & step latency waterfall."""

    __tablename__ = "ai_turn_traces"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(32), default="web", server_default="web", index=True)
    actor_type: Mapped[str] = mapped_column(String(24), default="ai_turn", server_default="ai_turn", index=True)
    agent_username: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    phase1_db_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    manager_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    tools_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    rag_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    final_reply_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    phase3_db_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    total_ms: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    tool_calls_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tool_names_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    outcome: Mapped[str] = mapped_column(String(32), default="ok", server_default="ok")
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class CustomerProfileMeta(Base):
    """Tenant-scoped CRM tags and internal agent notes for a customer email."""

    __tablename__ = "customer_profile_meta"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_customer_profile_meta_tenant_email"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    tags_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    notes_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class TenantAnalytics(Base):
    """DB-backed outcome counters scoped strictly by tenant."""

    __tablename__ = "tenant_analytics"

    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), primary_key=True, default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID)
    total_tickets: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    resolved_by_ai: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    handed_off_to_human: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    revenue_generated: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    upsell_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    intents_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    sentiments_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class CrmCompany(Base):
    """B2B / Wholesale Account entity linked to CRM Contacts and Deals."""

    __tablename__ = "crm_companies"
    __table_args__ = (UniqueConstraint("tenant_id", "domain", name="uq_crm_companies_tenant_domain"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True)
    tier: Mapped[str] = mapped_column(String(32), default="standard", server_default="standard")
    arr: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    owner_agent: Mapped[str | None] = mapped_column(String, nullable=True)
    custom_fields_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class Contact(Base):
    """First-class E-Commerce CRM Customer Record."""

    __tablename__ = "contacts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    company_id: Mapped[str | None] = mapped_column(String, ForeignKey("crm_companies.id"), nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    full_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    locale: Mapped[str | None] = mapped_column(String(24), nullable=True)
    tags_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    custom_fields_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    lifetime_value: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    orders_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_seen_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class ContactIdentity(Base):
    """Links multi-channel external handles (email, WhatsApp phone, IG/FB ID, Shopify ID) to one Contact."""

    __tablename__ = "contact_identities"
    __table_args__ = (UniqueConstraint("tenant_id", "channel", "external_id", name="uq_contact_identity_tenant_chan_ext"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    contact_id: Mapped[str] = mapped_column(String, ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)
    external_id: Mapped[str] = mapped_column(String(255), index=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class CrmDeal(Base):
    """E-Commerce sales, upsell, VIP retention, or attributed revenue pipeline opportunity."""

    __tablename__ = "crm_deals"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    company_id: Mapped[str | None] = mapped_column(String, ForeignKey("crm_companies.id"), nullable=True, index=True)
    contact_id: Mapped[str | None] = mapped_column(String, ForeignKey("contacts.id"), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String, ForeignKey("conversations.id"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    stage: Mapped[str] = mapped_column(String(32), default="lead", server_default="lead", index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    currency: Mapped[str] = mapped_column(String(8), default="USD", server_default="USD")
    assigned_agent: Mapped[str | None] = mapped_column(String, nullable=True)
    attributed_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attribution_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expected_close_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class CrmTask(Base):
    """Agent follow-up tasks and reminders attached to contacts, tickets, or deals."""

    __tablename__ = "crm_tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    contact_id: Mapped[str | None] = mapped_column(String, ForeignKey("contacts.id"), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String, ForeignKey("conversations.id"), nullable=True, index=True)
    deal_id: Mapped[str | None] = mapped_column(String, ForeignKey("crm_deals.id"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="open", server_default="open", index=True)
    priority: Mapped[str] = mapped_column(String(24), default="normal", server_default="normal")
    assigned_agent: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    due_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class CustomFieldDefinition(Base):
    """Custom metadata fields for contacts, conversations, or deals."""

    __tablename__ = "custom_field_definitions"
    __table_args__ = (UniqueConstraint("tenant_id", "entity_type", "field_key", name="uq_custom_field_tenant_entity_key"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    entity_type: Mapped[str] = mapped_column(String(32), index=True)
    field_key: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(120))
    field_type: Mapped[str] = mapped_column(String(24), default="text", server_default="text")
    options_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    required: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class ChannelAccount(Base):
    """Omnichannel endpoint configuration (Email, WhatsApp, Instagram, Messenger, SMS)."""

    __tablename__ = "channel_accounts"
    __table_args__ = (UniqueConstraint("tenant_id", "channel", "address_or_id", name="uq_channel_account_tenant_chan_addr"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(120))
    address_or_id: Mapped[str] = mapped_column(String(255), index=True)
    config_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    credentials_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class Team(Base):
    """Support department / skill group with capacity-aware & round-robin routing."""

    __tablename__ = "teams"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_team_tenant_slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(64), index=True)
    routing_strategy: Mapped[str] = mapped_column(String(32), default="round_robin", server_default="round_robin")
    max_concurrent_per_agent: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    sla_minutes_override: Mapped[int | None] = mapped_column(Integer, nullable=True)
    round_robin_cursor: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class TeamMember(Base):
    """Links an agent username to a support Team with skills and online availability."""

    __tablename__ = "team_members"
    __table_args__ = (UniqueConstraint("team_id", "agent_username", name="uq_team_member_team_agent"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    team_id: Mapped[str] = mapped_column(String, ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    agent_username: Mapped[str] = mapped_column(String(120), index=True)
    skills_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )


class WorkflowRule(Base):
    """Declarative If-This-Then-That automation rule evaluated on ticket/CRM lifecycle events."""

    __tablename__ = "workflow_rules"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    name: Mapped[str] = mapped_column(String(160))
    trigger_event: Mapped[str] = mapped_column(String(64), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true(), index=True)
    priority_order: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    conditions_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    actions_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    execution_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_executed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class WebhookEndpoint(Base):
    """Outbound webhook subscription with encrypted HMAC signing secret."""

    __tablename__ = "webhook_endpoints"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    name: Mapped[str] = mapped_column(String(120))
    url: Mapped[str] = mapped_column(String(500))
    events_json: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'"))
    signing_secret_enc: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true())
    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class WebhookDelivery(Base):
    """Reliable outbox & delivery ledger for outbound webhook events with exponential retries."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    endpoint_id: Mapped[str] = mapped_column(String, ForeignKey("webhook_endpoints.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    event_id: Mapped[str] = mapped_column(String(64), default=_new_uuid, index=True)
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    status: Mapped[str] = mapped_column(String(24), default="pending", server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    delivered_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class AiCustomTool(Base):
    """No-code HTTP AI action / procedure bound into LangGraph manager."""

    __tablename__ = "ai_custom_tools"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_ai_custom_tools_tenant_name"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    description: Mapped[str] = mapped_column(String(500))
    parameters_schema_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'"))
    endpoint_url: Mapped[str] = mapped_column(String(500))
    http_method: Mapped[str] = mapped_column(String(12), default="POST", server_default="POST")
    headers_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    requires_confirmation: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true(), index=True)
    execution_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class KnowledgeArticle(Base):
    """Dynamic Help Center CMS article."""

    __tablename__ = "knowledge_articles"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_knowledge_articles_tenant_slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    slug: Mapped[str] = mapped_column(String(120), index=True)
    category: Mapped[str] = mapped_column(String(80), default="General", server_default="General", index=True)
    title: Mapped[str] = mapped_column(String(255))
    summary: Mapped[str | None] = mapped_column(String(500), nullable=True)
    body_md: Mapped[str] = mapped_column(Text)
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa.true(), index=True)
    view_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    helpful_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    author_username: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None),
    )


class CallLog(Base):
    """Cloud Voice / Voicemail call record tied to Contact and omnichannel Conversation."""

    __tablename__ = "call_logs"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String, ForeignKey("conversations.id"), nullable=True, index=True)
    contact_id: Mapped[str | None] = mapped_column(String, ForeignKey("contacts.id"), nullable=True, index=True)
    direction: Mapped[str] = mapped_column(String(16), default="inbound", server_default="inbound")
    from_number: Mapped[str] = mapped_column(String(40))
    to_number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    external_call_sid: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), default="completed", server_default="completed")
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    recording_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    transcript_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


class AgentMention(Base):
    """Persistent @mention notifications extracted from internal team notes."""

    __tablename__ = "agent_mentions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    tenant_id: Mapped[str] = mapped_column(String, ForeignKey("tenants.id"), default=DEFAULT_TENANT_ID, server_default=DEFAULT_TENANT_ID, index=True)
    mentioned_username: Mapped[str] = mapped_column(String(120), index=True)
    author_username: Mapped[str] = mapped_column(String(120))
    conversation_session_id: Mapped[str] = mapped_column(String(64), index=True)
    message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snippet: Mapped[str] = mapped_column(String(400))
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false(), index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True
    )


TENANT_MODELS.extend([
    Conversation,
    Agent,
    AuditLog,
    KnowledgeGap,
    SystemSetting,
    CannedResponse,
    SavedView,
    ApiKey,
    AutomationRule,
    BackgroundJob,
    KnowledgeSource,
    UsageLog,
    AiTurnTrace,
    CustomerProfileMeta,
    TenantAnalytics,
    CrmCompany,
    Contact,
    ContactIdentity,
    CrmDeal,
    CrmTask,
    CustomFieldDefinition,
    ChannelAccount,
    Team,
    TeamMember,
    WorkflowRule,
    WebhookEndpoint,
    WebhookDelivery,
    AiCustomTool,
    KnowledgeArticle,
    CallLog,
    AgentMention,
])

# Storefront tables (products, orders, ...). Imported last so Base.metadata (Alembic) sees them.
from app.db import store_models  # noqa: E402,F401
