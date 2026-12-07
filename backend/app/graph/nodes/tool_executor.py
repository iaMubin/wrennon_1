"""
Executes whatever tools the manager planned this pass.

CHANGE (LLM-quality rewrite): gathered_context and tool_call_history
now ACCUMULATE across manager<->tool_executor loop iterations instead
of being overwritten. planned_tools itself is left untouched after
running (the manager overwrites it fresh on every pass anyway) so that
callers reading the final state — e.g. the semantic-cache check in
websocket_routes.py — still see what the *last* decision was. Use
tool_call_history if you need everything that ran across the whole
turn, not just the last pass.
"""

from app.graph.state import ConversationState
from app.services.tools import TOOL_EXECUTORS
from app.logger import logger
import json
import re
import time


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_US_FULL_ADDR_RE = re.compile(
    r"(?<!#)\b\d{1,5}\s+(?:(?:(?!\b(?:to|at|for|from|is|was|order)\b)[A-Za-z0-9'.#-]+)\s+){1,4}"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct|Way|Circle|Cir)\b"
    r"(?:\s*,\s*[A-Za-z .'-]{2,40}(?:,\s*|\s+)[A-Za-z]{2}\s+\d{5}(?:-\d{4})?)?",
    re.IGNORECASE,
)


def _extract_claimed_addresses(messages) -> list[str]:
    """Extract raw street addresses typed by the customer before PII masking."""
    found: list[str] = []
    for m in messages:
        if getattr(m, "type", "") != "human":
            continue
        raw = str(m.content or "")
        for match in _US_FULL_ADDR_RE.finditer(raw):
            cand = match.group(0).strip(" ,.")
            if cand and cand not in found:
                found.append(cand)
    return found


async def tool_executor_node(state: ConversationState) -> ConversationState:
    start_time = time.time()
    logger.info("Tool Executor Node: executing planned tools...")
    planned_tools = state.get("planned_tools", [])

    gathered_context = list(state.get("gathered_context", []))
    tool_call_history = list(state.get("tool_call_history", []))

    # Emails the customer themself typed (raw messages, before PII masking).
    claimed_emails: list[str] = []
    for m in state.get("messages", []):
        if getattr(m, "type", "") == "human":
            for e in _EMAIL_RE.findall(str(m.content)):
                if e.lower() not in (c.lower() for c in claimed_emails):
                    claimed_emails.append(e)

    # A customer signed in on the storefront already proved who they are (email comes from our signed session token).
    _logged_in = state.get("customer_email")
    if _logged_in and _logged_in.lower() not in [c.lower() for c in claimed_emails]:
        claimed_emails.append(_logged_in)
    claimed_addresses = _extract_claimed_addresses(state.get("messages", []))
    for tool_call in planned_tools:
        tool_name = tool_call.get("name")
        # Strip any LLM-supplied private "_" args, then add the trusted ones.
        tool_args = {k: v for k, v in (tool_call.get("args") or {}).items() if not str(k).startswith("_")}
        signature = f"{tool_name}:{json.dumps(tool_args, sort_keys=True)}"

        if tool_name in TOOL_EXECUTORS:
            logger.info(f"Executing tool: {tool_name} (arg keys: {sorted(tool_args)})")
            
            # Extract order_id to keep conversation state updated
            if "order_id" in tool_args:
                state["last_order_id"] = str(tool_args["order_id"])
                
            try:
                result = str(await TOOL_EXECUTORS[tool_name]({
                    **tool_args,
                    "_claimed_emails": claimed_emails,
                    "_claimed_addresses": claimed_addresses,
                    "_customer_email": state.get("customer_email"),
                    "_session_id": state.get("session_id", ""),
                    "_client_ip": state.get("client_ip", ""),
                    "_tenant_id": state.get("tenant_id", "default"),
                }))
                if len(result) > 1500:
                    from app.config import settings
                    from app.services.llm import _safe_llm_call
                    summary_prompt = f"Summarize this tool output concisely, focusing on key facts and policy details. Do not omit important data. \n\nOutput:\n{result}"
                    result = await _safe_llm_call([{"role": "user", "content": summary_prompt}], temperature=0.1, max_tokens=800, model_override=settings.llm_primary_model)
                gathered_context.append(f"Result from {tool_name}:\n{result}")
            except Exception as e:
                logger.error(f"Error executing {tool_name}: {e}")
                gathered_context.append(f"Failed to execute {tool_name}: {e}")
            tool_call_history.append(signature)
        else:
            from app.services.ai_custom_tools import execute_custom_ai_tool

            try:
                found, custom_result, _req_conf = await execute_custom_ai_tool(
                    state.get("tenant_id") or "default",
                    str(tool_name or ""),
                    tool_args,
                )
            except Exception as e:
                logger.error("Error executing custom tool %s: %s", tool_name, e)
                found, custom_result = True, f"Failed to execute {tool_name}: {e}"
            if found:
                gathered_context.append(f"Result from {tool_name}:\n{custom_result}")
                tool_call_history.append(signature)
            else:
                logger.warning(f"Unknown tool requested: {tool_name}")

    state["gathered_context"] = gathered_context
    state["tool_call_history"] = tool_call_history

    # Counts as a real node mutation (unlike a conditional-edge router),
    # so this is the correct place for the loop counter to live — see
    # builder.py's route_after_tools, which only ever reads this value.
    state["iteration_count"] = state.get("iteration_count", 0) + 1

    logger.info(f"[TIMING] Tool Executor Node took {time.time() - start_time:.3f}s")
    return state
