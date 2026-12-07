from __future__ import annotations
import time
from langgraph.graph import END, StateGraph
from app.logger import logger

from app.graph.nodes.handoff_node import handoff_node
from app.graph.nodes.manager_node import manager_node, MAX_ITERATIONS
from app.graph.nodes.tool_executor import tool_executor_node
from app.graph.nodes.final_reply_node import final_reply_node
from app.graph.state import ConversationState


async def _timed_manager(state: ConversationState) -> ConversationState:
    t0 = time.perf_counter()
    try:
        return await manager_node(state)
    finally:
        try:
            from app.services.turn_telemetry import active_turn_collector

            if (col := active_turn_collector.get()) is not None:
                col.add_manager_ms((time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            logger.debug("Telemetry manager_ms skipped: %s", exc)


async def _timed_tools(state: ConversationState) -> ConversationState:
    t0 = time.perf_counter()
    planned = [
        str(t.get("name"))
        for t in (state.get("planned_tools") or [])
        if isinstance(t, dict) and t.get("name")
    ]
    try:
        return await tool_executor_node(state)
    finally:
        try:
            from app.services.turn_telemetry import active_turn_collector

            if (col := active_turn_collector.get()) is not None:
                col.add_tools_ms((time.perf_counter() - t0) * 1000.0, planned)
        except Exception as exc:
            logger.debug("Telemetry tools_ms skipped: %s", exc)


async def _timed_final_reply(state: ConversationState) -> ConversationState:
    t0 = time.perf_counter()
    try:
        return await final_reply_node(state)
    finally:
        try:
            from app.services.turn_telemetry import active_turn_collector

            if (col := active_turn_collector.get()) is not None:
                col.add_final_reply_ms((time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            logger.debug("Telemetry final_reply_ms skipped: %s", exc)


def build_graph():
    graph = StateGraph(ConversationState)

    graph.add_node("manager", _timed_manager)
    graph.add_node("tool_executor", _timed_tools)
    graph.add_node("final_reply", _timed_final_reply)
    graph.add_node("handoff", handoff_node)

    graph.set_entry_point("manager")

    def route_after_manager(state: ConversationState) -> str:
        # NOTE: routing functions must be pure reads. LangGraph does not
        # persist mutations made inside a conditional-edge function back
        # into the graph's state — only a node's return value counts.
        # The turn_count safety valve therefore lives in manager_node.py
        # itself (it sets handoff_requested there); this function just
        # reacts to what's already in state.
        if state.get("handoff_requested") and state["conversation_mode"] != "pending_human":
            return "handoff"

        if state.get("direct_reply"):
            return END

        if state.get("planned_tools"):
            return "tool_executor"

        return "final_reply"

    graph.add_conditional_edges(
        "manager",
        route_after_manager,
        {
            "tool_executor": "tool_executor",
            "handoff": "handoff",
            "final_reply": "final_reply",
            END: END,
        },
    )

    def route_after_tools(state: ConversationState) -> str:
        if state.get("handoff_requested") and state["conversation_mode"] != "pending_human":
            return "handoff"

        # Loop back to the manager so it can react to what the tool(s)
        # actually returned, instead of blindly finalizing — this is what
        # makes the agent genuinely ReAct instead of one-shot classify.
        # iteration_count was already incremented by tool_executor_node
        # itself (a real node) — this function only reads it.
        if state.get("iteration_count", 0) >= MAX_ITERATIONS:
            logger.info("Manager reached max re-planning passes — finalizing reply now.")
            return "final_reply"
        return "manager"

    graph.add_conditional_edges(
        "tool_executor",
        route_after_tools,
        {
            "handoff": "handoff",
            "final_reply": "final_reply",
            "manager": "manager",
        },
    )

    graph.add_edge("handoff", "final_reply")
    graph.add_edge("final_reply", END)

    return graph.compile()
