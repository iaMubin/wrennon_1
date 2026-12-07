# Production operations

This service is operated as one merchant: Wrennon. The current database keeps the legacy `default` tenant ID for its existing records. Do not create a second active merchant or silently redirect another merchant's key into Wrennon.

## Production configuration

- Set `APP_ENV=production`, `SINGLE_MERCHANT_MODE=true`, a random `JWT_SECRET_KEY` (at least 32 characters), `SECRETS_ENCRYPTION_KEY`, an exact `CORS_ALLOWED_ORIGINS` list, a PostgreSQL `DATABASE_URL`, and a real `REDIS_URL`.
- Set `USE_MOCK_INTEGRATIONS=false`; production startup rejects demo integrations and the placeholder Pinecone key.
- Configure `SHOPIFY_API_KEY` and `SHOPIFY_STORE_URL`. The current Shopify provider is read-only. Refunds and subscription changes remain human-only.
- `ZENDESK_API_TOKEN`, `ZENDESK_SUBDOMAIN`, and `ZENDESK_EMAIL` enable external ticket creation. Without them, handoff remains in the Wrennon agent dashboard and no external ticket is claimed as created.
- The Render service mounts a persistent disk at `/app/uploads`. Keep `UPLOAD_MAX_TOTAL_BYTES` below disk capacity and retain an independent backup of that disk. A local disk is a single-instance deployment choice; use object storage before horizontal scaling.

## Release gates

Every pull request should pass the backend suite, deterministic graph evals, Ruff, Bandit, dependency audit, frontend audit, and static frontend mirror check. Run the manual live-model eval workflow before model, prompt, provider, or policy changes that can affect customer answers. Live evals make billable provider requests and must use synthetic customer data.

Keep a staging deployment with synthetic store credentials. Before production rollout, check `/health`, `/ready`, agent login, chat initialization, order lookup, human handoff, uploads, and the conversation export/erase path. Roll back the application image if a release causes a sustained SLO breach; do not roll back an already-applied schema migration unless its downgrade has been rehearsed.

## Reliability objectives

Treat these as initial objectives and tune them after collecting a month of production data:

| User journey | Initial objective | Measure |
| --- | --- | --- |
| Chat/API availability | 99.9% per rolling 28 days | Successful requests / valid requests |
| Chat API latency | p95 below 1 second, excluding model/provider time | Server-side request duration |
| WebSocket stability | 99.5% of sessions stay connected or reconnect within 10 seconds | Connected sessions and reconnects |
| Human handoff | 99% of escalations appear in the agent queue within 5 seconds | Handoff event to queue visibility |
| AI response quality | No critical safety or order-privacy regression in release evals | Deterministic plus sampled reviewed evals |

Alert on user-visible SLO burn, provider error rate/latency, Redis or database readiness, upload-disk pressure, LLM spend, and repeated human-handoff failures. Use request/trace IDs to join application, provider, and database diagnostics. Never add message text, credentials, tokens, or customer email to metric labels or routine logs.

LLM usage is recorded as provider, model, token counts, latency, status, and a request ID; prompts, completions, and customer identifiers are not stored. The protected `/api/analytics/llm-usage` endpoint reports aggregates. Configure `LLM_PRICING_JSON` with current per-million input/output rates to estimate cost; models without a configured rate remain `null` rather than showing a guessed amount. `LLM_USAGE_RETENTION_DAYS` defaults to 365 (30–3650, or 0 to disable deletion).

## Support automation and channels

`/api/automations` is manager/admin-only. Rules are event-triggered (`customer_message`, `handoff_requested`, `conversation_resolved`) and can only set a ticket priority, add a tag, or assign a known agent. Financial actions and arbitrary code are not supported. Agent review of customer return requests is available under `/api/agent/store/returns`; approving a return is not the same as issuing a payment refund.

The normalized inbound connector is `POST /api/channels/{email|whatsapp|instagram|facebook}/inbound`. A trusted merchant-side webhook relay must map provider events to `external_conversation_id`, `external_message_id`, `text`, and optional `customer_email`, then sign the exact JSON bytes with HMAC-SHA256 using `CHANNEL_WEBHOOK_SECRET` and send `X-Wrennon-Signature: sha256=<hex>`. Repeated provider message IDs are idempotent. Agent replies can be delivered to the same trusted relay by setting both `CHANNEL_OUTBOUND_URL` and `CHANNEL_OUTBOUND_SECRET`; it receives a signed message with a stable idempotency key. The relay owns vendor OAuth/token storage and provider-specific send APIs. If no outbound relay is configured, channel conversations are inbox-only and replies stay in Wrennon.

## Database and file recovery

Take an encrypted PostgreSQL backup at least daily, enable the provider's point-in-time recovery, and retain backups according to the merchant's data-retention policy. A backup is accepted only after a restore into an isolated staging database and a smoke test of conversations, messages, agents, settings, and audit records. Record the measured recovery point and recovery time after each drill.

The Render persistent upload disk is separate from PostgreSQL. Snapshot or copy it to encrypted object storage on the same schedule, and verify that a restored conversation's signed upload can be served after restoring both the database reference and the file. Keep customer data out of local development fixtures and backup test outputs.

## Security review

Use OWASP ASVS 5.0 as the release verification baseline and the OWASP API Security Top 10 as the API threat checklist. Review object-level authorization for every route that accepts a conversation, message, customer, upload, or ticket ID. Rotate any previously seeded/demo credentials and tokens; source-code cleanup alone does not change credentials already stored in the database. Rehearse encryption-key rotation and administrator recovery before enabling them in production.
