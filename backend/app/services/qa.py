import json
from app.db.session import SessionLocal
from app.db.models import Conversation, AnalyticsScorecard, KnowledgeGap
from app.services.llm import _safe_llm_call
from app.logger import logger
from app.security.kb_guard import MAX_QUESTION_CHARS, clean_draft
from app.security.pii import mask_pii
from app.security.sanitize import neutralize_markers

# Senders whose content must never be sent to an LLM provider or distilled into
# customer-visible knowledge: internal agent notes and system notes.
_EXCLUDED_SENDERS = {"agent_internal", "system"}


def build_safe_transcript(messages) -> str:
    """Transcript for QA / KB-gap prompts: internal notes dropped, PII masked,
    trusted-context markers neutralised (the text is untrusted data)."""
    lines = []
    for m in messages:
        if m.sender in _EXCLUDED_SENDERS:
            continue
        label = {"human": "Customer", "ai": "Bot", "agent": "Agent"}.get(m.sender, "Other")
        lines.append(f"{label}: {neutralize_markers(mask_pii(m.content or ''))}")
    return "\n".join(lines)

async def process_resolved_conversation_tasks(conversation_id: str):
    """Entry point for FastAPI BackgroundTasks when a conversation is resolved."""
    from app.db.tenancy import bind_session, current_tenant

    db = SessionLocal()
    token = None
    try:
        conv = db.query(Conversation).execution_options(skip_tenant_filter=True).filter(Conversation.id == conversation_id).first()
        if not conv:
            return
        token = current_tenant.set(conv.tenant_id)
        bind_session(db, conv.tenant_id)

        messages = conv.messages
        if not messages:
            return

        transcript = build_safe_transcript(messages)

        # 1. Generate Scorecard
        await _generate_scorecard(conversation_id, transcript, db)

        # 2. Detect Knowledge Gap (only relevant if handed off to a human agent)
        if conv.handled_by:
            await _detect_knowledge_gap(conversation_id, transcript, db)

    except Exception as e:
        logger.error(f"Failed to process background tasks for conv {conversation_id}: {e}")
        raise
    finally:
        if token is not None:
            current_tenant.reset(token)
        db.close()


async def _generate_scorecard(conversation_id: str, transcript: str, db):
    existing = db.query(AnalyticsScorecard).filter_by(conversation_id=conversation_id).first()
    if existing:
        return

    prompt = [
        {"role": "system", "content": (
            "You are an expert Quality Assurance bot for customer support. "
            "Analyze the transcript and provide a JSON scorecard.\n"
            "Format exactly as:\n"
            "{\n"
            "  \"empathy_score\": 1-10,\n"
            "  \"accuracy_score\": 1-10,\n"
            "  \"resolution_score\": 1-10,\n"
            "  \"csat_prediction\": 1-5,\n"
            "  \"feedback_notes\": \"Very short (max 10 words) on-point feedback\"\n"
            "}"
        )},
        {"role": "user", "content": f"Transcript:\n{transcript}"}
    ]

    try:
        res = await _safe_llm_call(prompt, is_json=True, max_tokens=1000, purpose="quality_scorecard")
        data = json.loads(res)
        scorecard = AnalyticsScorecard(
            conversation_id=conversation_id,
            empathy_score=data.get("empathy_score"),
            accuracy_score=data.get("accuracy_score"),
            resolution_score=data.get("resolution_score"),
            csat_prediction=data.get("csat_prediction"),
            feedback_notes=data.get("feedback_notes")
        )
        db.add(scorecard)
        db.commit()
    except Exception as e:
        logger.error(f"Failed to generate scorecard: {e}")
        db.rollback()
        raise


async def _detect_knowledge_gap(conversation_id: str, transcript: str, db):
    existing = db.query(KnowledgeGap).filter_by(conversation_id=conversation_id).first()
    if existing:
        return

    prompt = [
        {"role": "system", "content": (
            "You analyze human agent transcripts to find Knowledge Base gaps. "
            "Did the customer ask a specific policy/process question that the human agent answered, which should be documented? "
            "If NO, return: {\"has_gap\": false}\n"
            "If YES, return: {\n"
            "  \"has_gap\": true,\n"
            "  \"question\": \"The specific question asked\",\n"
            "  \"draft_article\": \"A drafted markdown article containing the human's answer to add to the KB\"\n"
            "}"
        )},
        {"role": "user", "content": f"Transcript:\n{transcript}"}
    ]

    try:
        res = await _safe_llm_call(prompt, is_json=True, max_tokens=1200, purpose="knowledge_gap")
        data = json.loads(res)
        if data.get("has_gap") and data.get("draft_article"):
            gap = KnowledgeGap(
                conversation_id=conversation_id,
                question=clean_draft(str(data.get("question", "Unknown Question")), MAX_QUESTION_CHARS),
                draft_article=clean_draft(str(data.get("draft_article")))
            )
            db.add(gap)
            db.commit()
    except Exception as e:
        logger.error(f"Failed to detect KB gap: {e}")
        db.rollback()
        raise
