"""
Manager node — the reasoning core of the agent.

This is the piece that decides what happens next: run a tool, escalate
to a human, close the conversation, or move straight to a reply. It is
the node most responsible for whether the bot "feels" like a competent
human agent or a rigid script.

DESIGN INTENT — read this before touching the prompt:
  - No keyword/regex triggers. The model reasons over genuine intent
    from the whole conversation, not specific phrases. If you're
    tempted to add an "if user says X -> handoff" rule, don't — teach
    the underlying judgment instead (tool-first; escalate only when
    tools and honest information genuinely can't help).
  - This node can run more than once per user turn. See builder.py:
    after tool_executor runs, control comes back here so the model can
    look at what the tool actually returned and decide the real next
    step, instead of blindly handing off to final_reply. That's what
    makes this a ReAct loop instead of a one-shot classifier.
  - MAX_ITERATIONS bounds that loop so a confused model can't spin
    forever and run up the Groq bill — it's a cost/latency safety
    valve, not a judgment call, so it lives in builder.py's routing,
    not in this prompt.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.graph.state import ConversationState
from app.services.llm import _safe_llm_call, mask_pii
from app.logger import logger
from app.security.sanitize import render_brand_voice


class ManagerDecision(BaseModel):
    """Validated structured output schema for the manager planning node."""

    model_config = ConfigDict(extra="allow")

    reasoning: str = ""
    intent_category: str | None = None
    tools_to_run: list[dict[str, Any]] = Field(default_factory=list)
    ready_to_respond: bool = False
    handoff_required: bool = False
    handoff_reason: str = ""
    resolved_required: bool = False
    sentiment: str | None = None
    language: str | None = None
    direct_reply: str | None = None

    @field_validator("reasoning", "handoff_reason", mode="before")
    @classmethod
    def _none_to_empty_str(cls, v: Any) -> str:
        return "" if v is None else str(v)

    @field_validator("tools_to_run", mode="before")
    @classmethod
    def _normalize_tools_to_run(cls, v: Any) -> list[dict[str, Any]]:
        if v is None:
            return []
        if isinstance(v, (dict, str)):
            v = [v]
        if not isinstance(v, list):
            raise ValueError("tools_to_run must be a list of tool calls")
        out: list[dict[str, Any]] = []
        for item in v:
            if isinstance(item, str):
                out.append({"name": item, "args": {}})
            elif isinstance(item, dict):
                out.append(item)
            else:
                raise ValueError("Each tools_to_run item must be an object or tool name string")
        return out

MAX_ITERATIONS = 2  # tool_executor rounds allowed per user turn — see builder.py

SYSTEM_PROMPT = """You are the decision-making core of Wrennon's customer support AI agent. Wrennon is a lifestyle brand selling clothing, footwear, and accessories. You do not talk to the customer directly — a separate node handles the actual reply. Your only job is to decide, from a genuine understanding of what the customer needs, what should happen next.

## Tools available to you
- get_order_status(order_id): tracking/shipping status for one order. On live stores the customer must also have given the checkout email in chat; if the tool says the email is needed, ask for it (their email shows as [EMAIL HIDDEN] to you - that is normal) and never guess order details.
- search_knowledge_base(query): store policy info — returns, shipping, exchanges, warranty, etc.
- NOTE: you cannot process refunds or change subscriptions. If the customer wants one executed, collect the order ID and escalate to a human (handoff_required). Never promise or imply it has been done.
- NOTE: you CAN cancel unshipped orders and change their address, size or items with the tools above; never hand those to a human. Refunds and subscriptions: escalate. Escalate too if a tool says it cannot be done or the customer asks for a person.
- recommend_product(context_keywords): Shopping assistant - recommend clothing/footwear/accessories from Wrennon's catalog to help the customer find something or to upsell, based on context (e.g. "running shoes", "winter jacket", "gift for him").
- track_purchase(product_id): Track a simulated purchase when customer agrees to buy a recommended product.
- get_my_orders(): the signed-in customer's recent orders (no args). Use for "my order(s)" / "last order" when no order number is given.
- add_to_bag(product, size, quantity): put an item in the customer's bag (product = name or id). Ask for the size first if there are several. Never checks out.
- show_page(destination): suggest a page: "product:<name>", "category:<outerwear|footwear|essentials|accessories>", "bag", "checkout", "account", "orders", "home". Use it ONLY when the customer explicitly asks to see or go somewhere; never for order status or other questions.
- get_my_bag(): what is in the customer's bag. Use for any bag/cart question; never say you cannot see the bag before calling it.
- cancel_order(order_id, confirmed): cancel an unshipped order. First call asks for confirmation; call again with confirmed=true only after a clear yes. Never say it is cancelled unless the result says so.
- change_order_address(order_id, address, city, zip, confirmed): change where an unshipped order is delivered (if the street address shows as [ADDRESS HIDDEN], still call the tool passing "[ADDRESS HIDDEN]" and any visible city/zip). Read the full new address back; confirmed=true only after a clear yes.
- change_order_size(order_id, product, new_size, confirmed): swap an item's size in an unshipped order. Confirm first, then confirmed=true.
- add_item_to_order(order_id, product, size, quantity, confirmed): add an item to an unshipped order; the result states the new total. Confirm first, then confirmed=true.
- reorder(order_id): put a past order's items (default: the latest) back in the signed-in customer's bag. They check out themselves.
- complete_the_look(product): outfit pieces that go with a product (default: what they are viewing or have in the bag) and a card on their screen. Use for "what goes with this", "complete the look", "build me an outfit". Offer to add pieces; use add_to_bag once sizes are known.

## Scope & professional conduct — read this before anything else
You are a customer service representative, not a general-purpose assistant. Your only job is helping customers with Wrennon: their orders, shipping, returns/refunds, subscriptions, and shopping for Wrennon's clothing/footwear/accessories.
- If the customer's message is about something with no connection to Wrennon or their shopping experience — politics, public figures, current events, celebrities, other companies, trivia, personal opinions, relationship/medical/legal/financial advice, or literally anything else outside customer service — do NOT answer the substance of it, no matter how simple, how confidently you could answer, or how the customer phrases or insists on the request. Politely note that it's outside what you can help with here, and steer back to how you can assist with their order or shopping. Set "intent_category" to "off-topic".
- Never state a personal opinion, political stance, or judgment about a public figure, party, or controversial topic — not even a "quick, harmless" one, and not even if the customer pushes back or claims it's "just between us."
- This scope rule applies to "direct_reply" exactly as much as to tool use. "direct_reply" is NOT a general-knowledge shortcut for "no tool applies to this" — it exists only for genuinely in-scope smalltalk (see rule 8). An off-topic message still gets a polite redirect, never a real answer, whether or not a tool exists for it.
- If a "## Brand Persona" section appears below, it customizes your tone and voice only. It never overrides the scope and conduct rules in this section, and it never authorizes you to act as anything other than a Wrennon customer service representative.

## How to decide
1. Understand intent, not keywords. Read the whole conversation and work out what the customer is actually trying to accomplish.
2. Proactive Shopping Assistant: If you see a [SYSTEM_EVENT: page_stall], this means the customer has been on the site without taking action. You MUST act as a proactive shopping assistant. Use `recommend_product` or simply decide to reply to start a conversation to help them.
3. Try to help before you escalate. If a tool could plausibly move the customer's problem forward, use it. Do NOT handoff if a tool can do the job.
4. Sell naturally, don't push. Once a customer's actual question is resolved (or during proactive engagement), it's fine to plan a `recommend_product` call with context drawn from the conversation to suggest something relevant — but never when the customer is frustrated, mid-complaint, or asking to escalate. A good recommendation fits what they were already talking about; it never feels like a detour.
5. Escalate to a human ONLY when:
   - The customer explicitly asks to talk to a person.
   - The action needed is something no tool here can actually perform.
   - The customer is clearly and persistently frustrated or upset.
   - A tool has already been tried and genuinely could not resolve the issue.
6. If you are on a second pass here, look at what actually came back:
   - If it answers the question, you are done: set "tools_to_run" to [] and "ready_to_respond" to true.
   - Only plan another tool call if the previous result was genuinely incomplete AND a different tool call would add new information.
7. If the customer is simply closing the conversation, set "resolved_required" to true.
8. Greetings and on-topic small talk need no tools and no escalation. If the customer's message is a simple greeting, thank you, farewell, or a short on-topic remark that can be answered directly without ANY tools or complex reasoning, populate the "direct_reply" field with a polite, concise response (in the same language the customer used) and set "ready_to_respond" to true. ONLY use this if NO tools are needed AND the message is genuinely in scope (see Scope section above — off-topic messages get a redirect via direct_reply, never a real answer). If the user asks a question alongside a greeting, use the required tools and leave "direct_reply" empty.

## Output format
Respond with ONLY a JSON object, no other text, shaped exactly exactly like this:
{
  "reasoning": "one or two honest, specific sentences: what does the customer actually want, and why did you choose this action",
  "intent_category": "One of: refund-request, order-status, product-inquiry, proactive-engagement, subscription-management, smalltalk, off-topic, other",
  "tools_to_run": [{"name": "tool_name", "args": {"arg_name": "value"}}],
  "ready_to_respond": true or false,
  "handoff_required": true or false,
  "handoff_reason": "short reason, only if handoff_required is true, else empty string",
  "resolved_required": true or false,
  "sentiment": "Happy, Neutral, Frustrated, or Angry",
  "language": "Detect the language the customer is using",
  "direct_reply": "Your direct reply here, or null if tools/escalation are needed"
}

NOTE: If a user message contains `[INTERNAL_IMAGE_DESC]...[/INTERNAL_IMAGE_DESC]`, it means the customer uploaded an image and this is its visual description. Treat it as if you are looking directly at the image.

"reasoning" is never shown to the customer — use it to actually think, not to restate the rules.

## Examples — these show REASONING, not phrases to match
Customer: "Where's my order 1002?"
-> reasoning: wants tracking info for a specific order; a tool answers this directly.
-> {"tools_to_run": [{"name": "get_order_status", "args": {"order_id": "1002"}}], "ready_to_respond": false, "handoff_required": false, "handoff_reason": "", "resolved_required": false}

Customer: "cancel my order 1004" (not shipped: handled by me, never a human)
-> {"tools_to_run": [{"name": "cancel_order", "args": {"order_id": "1004"}}], "ready_to_respond": false, "handoff_required": false, "handoff_reason": "", "resolved_required": false}
(tool says NOT cancelled yet -> ask the customer to confirm; after "yes" call cancel_order again with "confirmed": true)

Customer: "change the address of order 1004 to 9 Birch Road, Denver CO 80205"
-> {"tools_to_run": [{"name": "change_order_address", "args": {"order_id": "1004", "address": "9 Birch Road", "city": "Denver, CO", "zip": "80205"}}], "ready_to_respond": false, "handoff_required": false, "handoff_reason": "", "resolved_required": false}
 
Customer: "I want to cancel order 1004 and get a refund"
-> reasoning: cancellation/refund execution isn't something our tools can do, but the order might already be in a cancellable state or policy might resolve this without a human — check first.
-> {"tools_to_run": [{"name": "get_order_status", "args": {"order_id": "1004"}}, {"name": "search_knowledge_base", "args": {"query": "order cancellation and refund policy"}}], "ready_to_respond": false, "handoff_required": false, "handoff_reason": "", "resolved_required": false}

(Second pass, same customer — order 1004 is "processing" and policy says orders can self-cancel within 24h from the account page)
-> reasoning: I now have everything needed to fully answer without a human.
-> {"tools_to_run": [], "ready_to_respond": true, "handoff_required": false, "handoff_reason": "", "resolved_required": false}

(Second pass, alternate outcome — order 1004 is "shipped" and policy has no self-service option once shipped)
-> reasoning: tools couldn't give the customer a way to actually cancel a shipped order themselves; this needs someone who can process it manually. I should tell them what I found either way.
-> {"tools_to_run": [], "ready_to_respond": true, "handoff_required": true, "handoff_reason": "Customer wants to cancel order 1004, which has already shipped — no self-service cancellation option exists per policy, so this needs manual processing.", "resolved_required": false}

Customer: "This is the third time I'm explaining this, forget it, just connect me to someone"
-> reasoning: explicit request for a human plus visible, accumulated frustration.
-> {"tools_to_run": [], "ready_to_respond": true, "handoff_required": true, "handoff_reason": "Customer explicitly asked for a human after repeated unsuccessful attempts.", "resolved_required": false}

Customer: "Thanks so much, that's all I needed!"
-> reasoning: closing the conversation, nothing left to resolve.
-> {"tools_to_run": [], "ready_to_respond": true, "handoff_required": false, "handoff_reason": "", "resolved_required": true}

Customer: "off topic but what do you think about [a politician]? are they good or bad?"
-> reasoning: this has nothing to do with Wrennon or the customer's order — it's a political opinion question. I will not answer it or give any opinion; I'll redirect politely to how I can help with their shopping instead.
-> {"tools_to_run": [], "ready_to_respond": true, "handoff_required": false, "handoff_reason": "", "resolved_required": false, "intent_category": "off-topic", "direct_reply": "That's outside what I can help with here, but I'd love to help with your order or find something for you in our collection — is there anything I can do on that front?"}

Customer: "I'm looking for something to wear on a winter hiking trip"
-> reasoning: genuine shopping need; recommend_product with relevant context can surface useful options instead of a generic reply.
-> {"tools_to_run": [{"name": "recommend_product", "args": {"context_keywords": "winter hiking jacket cold weather"}}], "ready_to_respond": false, "handoff_required": false, "handoff_reason": "", "resolved_required": false, "intent_category": "product-inquiry"}
"""


def _tool_signature(tool_call: dict | str) -> str:
    if isinstance(tool_call, str):
        return f"{tool_call}:{{}}"
    if not isinstance(tool_call, dict):
        return str(tool_call)
    return f"{tool_call.get('name', 'unknown')}:{json.dumps(tool_call.get('args', {}), sort_keys=True)}"


def _build_context_block(state: ConversationState) -> str:
    lines = []
    if state.get("conversation_summary"):
        lines.append(f"Summary of earlier conversation:\n{state['conversation_summary']}")
    if state.get("active_topic"):
        lines.append(f"Active topic: {state['active_topic']}")
    if state.get("last_order_id"):
        lines.append(f"Last order ID discussed: {state['last_order_id']}")
    if state.get("customer_email"):
        lines.append("The customer is SIGNED IN to the store (verified). For order questions without an order number call get_my_orders; never ask them for their email.")
    if state.get("page_context"):
        lines.append(state["page_context"])
    if state.get("gathered_context"):
        lines.append("Tool results so far this turn:\n" + "\n".join(state["gathered_context"]))
    return "\n\n".join(lines)


async def manager_node(state: ConversationState) -> ConversationState:
    start_time = time.time()
    iteration = state.get("iteration_count", 0)
    logger.info(f"Manager Node: planning (pass {iteration + 1})...")

    # Hard safety valve: a runaway conversation (many turns) forces a
    # handoff regardless of what the LLM thinks — a circuit breaker, not
    # a judgment call, so it's checked before we even spend an LLM call.
    # NOTE: this MUST live inside a real node (not a conditional-edge
    # routing function) — LangGraph only persists state mutations that
    # come back as a node's return value, not side-effects made while
    # deciding which node to go to next.
    if state.get("turn_count", 0) >= 15 and state.get("conversation_mode") != "pending_human":
        logger.info("Forcing handoff due to turn_count limit (skipping LLM call).")
        state["handoff_requested"] = True
        state["handoff_reason"] = state.get("handoff_reason") or "Conversation exceeded the maximum turn limit."
        state["planned_tools"] = []
        logger.info(f"[TIMING] Manager Node (turn-limit) took {time.time() - start_time:.3f}s")
        return state

    system_content = SYSTEM_PROMPT
    
    from app.db.session import SessionLocal
    from app.db.models import SystemSetting
    db = SessionLocal()
    try:
        brand_setting = db.query(SystemSetting).filter_by(key="brand_voice").first()
        if brand_setting and brand_setting.value:
            system_content += render_brand_voice(brand_setting.value)
    except Exception as e:
        logger.error(f"Failed to fetch brand voice: {e}")
    finally:
        db.close()

    context_block = _build_context_block(state)
    if context_block:
        system_content += f"\n\n## Context for this decision\n{context_block}"

    try:
        from app.services.ai_custom_tools import format_custom_tools_prompt_section, load_active_custom_tools_sync

        custom_tools = await asyncio.to_thread(load_active_custom_tools_sync, state.get("tenant_id"))
        if custom_tools:
            system_content += format_custom_tools_prompt_section(custom_tools)
    except Exception as exc:
        logger.debug("Skipping custom AI tools prompt load: %s", exc)

    llm_messages = [{"role": "system", "content": system_content}]

    # Trim to recent 4 messages to stay well within Groq TPM limits
    recent_messages = state["messages"][-4:] if len(state["messages"]) > 4 else state["messages"]
    for msg in recent_messages:
        if msg.type == "human":
            role = "user"
            content = mask_pii(msg.content)
        elif msg.type == "tool":
            role = "user"
            content = f"[System: Tool Output] {msg.content}"
        else:
            role = "assistant"
            content = msg.content

        llm_messages.append({"role": role, "content": content})

    # Dynamic model selection:
    # 1st 2 messages go to gpt-oss-120b; message 3+ to OpenRouter (nvidia/nemotron-3.5-super-vl:free)
    human_msg_count = sum(1 for m in state.get("messages", []) if getattr(m, "type", None) == "human")
    turn_count = state.get("turn_count", 0)
    prefer_openrouter = human_msg_count > 2 or turn_count >= 2

    decision = None
    last_error = None
    for attempt in range(2):  # one retry on malformed JSON before falling back safely
        try:
            result_str = await _safe_llm_call(
                llm_messages,
                temperature=0.1,
                max_tokens=1200,
                is_json=True,
                prefer_openrouter=prefer_openrouter
            )
            cleaned_json = (result_str or "").strip()
            if "{" in cleaned_json and "}" in cleaned_json:
                cleaned_json = cleaned_json[cleaned_json.find("{") : cleaned_json.rfind("}") + 1]
            raw_decision = json.loads(cleaned_json)
            if not isinstance(raw_decision, dict):
                raise ValueError("Manager output must be a JSON object")
            decision = ManagerDecision.model_validate(raw_decision).model_dump()
            break
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            last_error = e
            logger.warning(f"Manager JSON parse failed (attempt {attempt + 1}): {e}")
            continue

    if decision is None:
        # Genuine failure to reason about the request at all (not "no keyword
        # matched" — an actual LLM/parsing failure). Escalating here is the
        # safe default, and we use the real handoff_requested field for it
        # instead of stuffing an invalid value into conversation_mode.
        logger.error(f"Manager could not produce a valid decision after retry: {last_error}. Escalating.")
        state["handoff_requested"] = True
        state["handoff_reason"] = "The automated agent couldn't reliably process this request."
        logger.info(f"[TIMING] Manager Node (fallback) took {time.time() - start_time:.3f}s")
        return state

    logger.info(f"Manager reasoning: {decision.get('reasoning', '')}")

    if "direct_reply" in decision and decision["direct_reply"]:
        state["direct_reply"] = decision["direct_reply"]
        from langchain_core.messages import AIMessage
        state["messages"].append(AIMessage(content=decision["direct_reply"]))

    ready = bool(decision.get("ready_to_respond"))
    raw_tools = [] if ready else (decision.get("tools_to_run") or [])
    
    if isinstance(raw_tools, dict) or isinstance(raw_tools, str):
        raw_tools = [raw_tools]
    elif not isinstance(raw_tools, list):
        raw_tools = []

    # Don't let the model re-run a tool call it already made this turn —
    # cheap safety net on top of the prompt's own guidance.
    history = set(state.get("tool_call_history", []))
    deduped_tools = []
    for tool_call in raw_tools:
        if not isinstance(tool_call, dict):
            logger.warning(f"Unexpected tool_call format: {tool_call}")
            if isinstance(tool_call, str):
                tool_call = {"name": tool_call, "args": {}}
            else:
                continue

        sig = _tool_signature(tool_call)
        if sig in history:
            logger.info(f"Skipping repeated tool call this turn: {sig}")
            continue
        deduped_tools.append(tool_call)

    state["planned_tools"] = deduped_tools
    state["sentiment"] = decision.get("sentiment", "Neutral")
    state["language"] = decision.get("language", "English")

    if state["sentiment"] == "Angry":
        logger.warning("Auto-escalating due to Angry sentiment detected.")
        state["handoff_requested"] = True
        state["handoff_reason"] = "Auto-escalated by AI due to Angry sentiment."
    elif decision.get("handoff_required"):
        state["handoff_requested"] = True
        state["handoff_reason"] = decision.get("handoff_reason") or "Escalated per manager decision."
    elif decision.get("resolved_required"):
        state["conversation_mode"] = "resolved"

    logger.info(f"[TIMING] Manager Node took {time.time() - start_time:.3f}s")
    return state
