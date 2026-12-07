"""
Phase 7 & 8: Human-In-The-Loop High-Sensitivity Write Gating & Production Durability.
Implements interrupt-based human approval for sensitive memory scopes (CONFIDENTIAL, RESTRICTED, TOP_SECRET)
and durable checkpointer support.
"""

import kryptodb
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional, Union
import json
from pydantic import BaseModel, Field, field_validator
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage, ToolMessage, SystemMessage
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
import os
import httpx
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import interrupt
SENSITIVE_SCOPES = frozenset({"pii", "finance", "medical", "hr", "secrets", "restricted", "confidential", "top_secret"})

def is_sensitive_scope(scope: Optional[str]) -> bool:
    if not scope:
        return False
    clean = str(scope).strip().lower()
    if clean.startswith(("confidential:", "restricted:", "top_secret:")):
        return True
    tokens = set(re.split(r"[:/\-_\s]+", clean))
    return bool(tokens & SENSITIVE_SCOPES or any(s in clean for s in SENSITIVE_SCOPES))


def get_agent(aid: str):
    from kryptodb.core.identity.authentication import authenticator
    for a in authenticator.list_agents():
        if a.get("id") == aid:
            return a
    return None
from kryptodb.core.memory.turn_analysis import turn_analyzer, LLMTurnAnalyzer, TurnAnalysisResult, SegmentType
from kryptodb.core.memory.write_policy import validate_proposal, WritePolicyViolation
from kryptodb.core.memory.rejection_store import record_rejection, is_proposal_rejected
from kryptodb.core.retrieval.memory_context import format_injected_memory_context, check_grounding
from kryptodb.core.settings import settings
from kryptodb.agent_runtime.langgraph.credentials import current_credentials
from kryptodb.agent_runtime.langgraph.facts import (
    describe_fact,
    facts_from_search_hits,
    find_retraction_targets,
    memory_event,
    merge_events,
    split_by_relevance,
    stored_facts,
    tool_outcome,
)

logger = logging.getLogger(__name__)

DAEMON_URL = os.environ.get("KRYPTODB_URL", "http://localhost:8000").rstrip("/")


def get_agent_id() -> str:
    credentials = current_credentials()
    return credentials.agent_id if credentials else os.environ.get("AGENT_ID", "Agent-1")


def get_api_key() -> str:
    """The bound run's key, or the process-wide key when the graph runs standalone."""
    credentials = current_credentials()
    if credentials:
        return credentials.api_key
    key_file = os.environ.get("KRYPTODB_API_KEY_FILE")
    if key_file:
        try:
            with open(key_file, "r", encoding="utf-8") as fh:
                key = fh.read().strip()
            if key:
                return key
        except OSError:
            pass
    return os.environ.get("KRYPTODB_API_KEY", "")


def request_headers() -> dict[str, str]:
    headers = {"Authorization": f"Bearer {get_api_key()}"}
    credentials = current_credentials()
    if credentials:
        # Honored only for admin keys; agent keys are always pinned to their own tenant.
        headers["X-Tenant-ID"] = credentials.tenant_id
    session_id = os.environ.get("KRYPTODB_SESSION_ID")
    if session_id:
        headers["X-Session-ID"] = session_id
    return headers


def authorized_scopes(state: "AgentState") -> List[str]:
    """Scopes this run may use; ["*"] for wildcard principals."""
    credentials = current_credentials()
    if credentials:
        return sorted(credentials.scopes)
    agent = get_agent(state.agent_id)
    if agent:
        return list(agent.get("allowed_scopes", []))
    return [] if is_auto_scope(state.user_scope) else [state.user_scope]


@tool
def query_memory_tool(
    query: Optional[Any] = None,
    subject_id: Optional[str] = None,
    requested_scope: Optional[str] = None,
    mode: str = "local"
) -> str:
    """Retrieve facts from memory substrate."""
    if isinstance(query, dict):
        query_str = query.get("query") or query.get("term") or query.get("keywords") or ""
    elif query is not None:
        query_str = str(query).strip()
    else:
        query_str = ""

    body: Dict[str, Any] = {"query": query_str, "top_k": 10}
    if not is_auto_scope(requested_scope):
        body["scopes"] = [requested_scope]  # omitted: the API searches every authorized scope
    try:
        response = httpx.post(
            f"{DAEMON_URL}/v1/memory/search",
            headers=request_headers(),
            json=body,
            timeout=10.0
        )
        if response.status_code in (401, 403):
            return json.dumps({"status": "denied_permission", "facts": [], "scope": requested_scope})
        if response.status_code != 200:
            return json.dumps({"status": "unavailable", "facts": [], "error": f"HTTP {response.status_code}"})
        return json.dumps({"status": "ok", "facts": facts_from_search_hits(response.json())}, indent=2)
    except Exception as exc:
        logger.warning("Memory search failed: %s", exc)
        return json.dumps({"status": "unavailable", "facts": [], "error": str(exc)})


@tool
def propose_fact_tool(
    subject: str,
    predicate: str,
    obj: str,
    scope: str = "default",
    description: Optional[str] = None,
) -> str:
    """Store a factual relationship in the memory substrate."""
    # Strictly route writes through daemon HTTP API (never bypass auth/PolicyEngine)
    try:
        response = httpx.post(
            f"{DAEMON_URL}/v1/memory/propose",
            headers=request_headers(),
            json={
                "subject": subject,
                "predicate": predicate,
                "object": obj,
                "description": description or f"{subject} {predicate} {obj}",
                "scope": scope,
            },
            timeout=5.0,
        )
        if response.status_code == 200:
            return json.dumps(response.json(), indent=2)
        return json.dumps({
            "status": "error",
            "code": response.status_code,
            "detail": response.text[:300],
        })
    except Exception as exc:
        logger.warning("Daemon HTTP remember failed: %s", exc)
        return json.dumps({"status": "error", "code": 503, "detail": str(exc)})


@tool
def revoke_fact_tool(fact_id: str) -> str:
    """Revoke a stored fact by its id."""
    # Strictly route revocations through daemon HTTP API (never bypass auth/PolicyEngine)
    try:
        response = httpx.delete(
            f"{DAEMON_URL}/v1/memory/{fact_id}",
            headers=request_headers(),
            timeout=5.0,
        )
        if response.status_code == 200:
            return json.dumps(response.json(), indent=2)
        return json.dumps({
            "status": "error",
            "code": response.status_code,
            "detail": response.text[:300],
        })
    except Exception as exc:
        logger.warning("Daemon revoke endpoint failed: %s", exc)
        return json.dumps({"status": "error", "code": 503, "detail": str(exc)})


KRYPTODB_TOOLS = [query_memory_tool, propose_fact_tool, revoke_fact_tool]


from kryptodb.core.memory.delta_extractor import (
    FactItem,
    FactExtractionPatch,
    ScopeSelectionError,
    is_auto_scope,
    resolve_scope_for_content,
    extract_facts_from_messages,
    extract_state_deltas,
    ProposedMutation,
    DeltaAction,
)


def _fact_key(fact: Dict[str, Any]) -> tuple:
    """Return a stable identity for a recalled graph edge."""
    return (
        fact.get("edge_id") or fact.get("id"),
        fact.get("subject"),
        fact.get("predicate"),
        fact.get("object", fact.get("obj")),
        fact.get("permission_scope", fact.get("scope")),
    )


def _dedupe_facts(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove repeated edges while preserving retrieval order."""
    unique = []
    seen = set()
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        key = _fact_key(fact)
        if key not in seen:
            seen.add(key)
            unique.append(fact)
    return unique




from enum import Enum


class MessageIntent(str, Enum):
    INQUIRY = "inquiry"
    STATEMENT = "statement"
    MIXED = "mixed"
    CHITCHAT = "chitchat"
    COMMAND = "command"


class IntentClassificationResult(BaseModel):
    intent: MessageIntent = Field(
        ...,
        description=(
            "Primary intent of the message:\n"
            "- 'inquiry': Pure question or query seeking information from memory (e.g. 'What is my favorite color?').\n"
            "- 'statement': Pure factual disclosure, personal info, preference to remember (e.g. 'My favorite color is emerald green').\n"
            "- 'mixed': Contains BOTH an inquiry/question AND new factual info or preference to remember (e.g. 'I am a vegetarian looking for meal boxes for 2. What plans do you have?').\n"
            "- 'chitchat': Greetings, pleasantries, small talk, gratitude (e.g. 'Hello', 'Thanks').\n"
            "- 'command': Direct operational commands (reset, delete, clear)."
        )
    )
    should_search_memory: bool = Field(
        ...,
        description="True if memory should be searched to answer questions or verify context."
    )
    should_store_memory: bool = Field(
        ...,
        description="True if there is factual information, preferences, or updates that must be saved into graph memory."
    )
    inquiry_text: Optional[str] = Field(
        default=None,
        description="The extracted question or inquiry clause (e.g. 'What plans do you have for this week?', 'Where can I find pizza?')."
    )
    info_text: Optional[str] = Field(
        default=None,
        description="The extracted factual statement or preference clause to be durably saved (e.g. 'I am a vegetarian looking for meals for 2', 'Alice is the new CTO')."
    )
    search_keywords: Optional[str] = Field(
        default=None,
        description="Concise keywords or entities for the memory retrieval search (e.g. 'meal plans', 'pizza', 'Alice CTO')."
    )
    reasoning: Optional[str] = Field(
        default=None,
        description="Brief explanation of why this intent was selected and how clauses were decomposed."
    )


class AgentState(BaseModel):
    """Pydantic State Schema for the KryptoDB Agent Graph."""
    messages: Annotated[List[Any], add_messages] = Field(default_factory=list, description="Conversation messages and tool calls")
    user_scope: str = Field(default="AUTO", description="Authorization scope for memory queries/writes (default AUTO for autonomous routing)")
    agent_id: str = Field(default="agent-1", description="Identifier of the executing agent")
    tenant_id: Optional[str] = Field(default=None, description="Tenant that owns this thread")
    intent: Optional[str] = Field(default=None, description="Classified intent: inquiry, statement, mixed, chitchat, command")
    should_search_memory: bool = Field(default=True, description="Whether to search memory for context")
    should_store_memory: bool = Field(default=False, description="Whether to store durable facts into memory")
    inquiry_text: Optional[str] = Field(default=None, description="Extracted inquiry or question clause")
    info_text: Optional[str] = Field(default=None, description="Extracted factual statement or info clause to remember")
    search_keywords: Optional[str] = Field(default=None, description="Keywords/entities extracted for memory search")
    recalled_facts: List[Dict[str, Any]] = Field(default_factory=list, description="Facts recalled from memory substrate")
    denied_recalls: List[Dict[str, Any]] = Field(default_factory=list, description="Access denials encountered during recall")
    pending_facts: List[Dict[str, Any]] = Field(default_factory=list, description="Extracted candidate facts awaiting write")
    conflicting_facts: List[Dict[str, Any]] = Field(default_factory=list, description="Colliding facts detected on same Subject+Predicate")
    durable_segments: List[Dict[str, Any]] = Field(default_factory=list, description="Durable segments from TurnAnalyzer")
    rejected_fact_hashes: List[str] = Field(default_factory=list, description="Hashes of rejected fact proposals to prevent re-proposing")
    reasoning_output: Optional[str] = Field(default=None, description="Output/thoughts from reasoning node")
    final_response: Optional[str] = Field(default=None, description="Clean user-facing response from assistant")
    recall_error: Optional[str] = Field(default=None, description="Why memory could not be searched this turn")
    system_events: Annotated[List[Dict[str, Any]], merge_events] = Field(default_factory=list, description="Internal system and lifecycle commit events")
    status: str = Field(default="initialized", description="Current execution state status")

    @field_validator("user_scope")
    @classmethod
    def validate_user_scope(cls, v: str) -> str:
        if not v or not isinstance(v, str) or not v.strip():
            raise ValueError("user_scope must be a non-empty string")
        return v.strip()

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, v: str) -> str:
        if not v or not isinstance(v, str) or not v.strip():
            raise ValueError("agent_id must be a non-empty string")
        return v.strip()


def create_intent_classifier_node(llm: Optional[Any] = None, analyzer: Optional[Any] = None):
    """Factory creating intent_classifier node using TurnAnalyzer for discourse decomposition."""
    active_analyzer = analyzer or (LLMTurnAnalyzer(llm=llm) if llm else turn_analyzer)

    def intent_classifier_node(state: AgentState) -> Dict[str, Any]:
        latest_msg = ""
        for m in reversed(state.messages):
            if isinstance(m, HumanMessage):
                latest_msg = m.content
                break
            elif isinstance(m, dict) and m.get("role") == "user":
                latest_msg = m.get("content", "")
                break

        latest_clean = latest_msg.strip()
        if not latest_clean:
            return {
                "intent": MessageIntent.CHITCHAT.value,
                "should_search_memory": False,
                "should_store_memory": False,
                "inquiry_text": None,
                "info_text": None,
                "search_keywords": "",
                "durable_segments": [],
                "recalled_facts": list(state.recalled_facts or []),
                "denied_recalls": list(state.denied_recalls or []),
                "pending_facts": [],
                "conflicting_facts": [],
                "status": "classified",
            }

        analysis: TurnAnalysisResult = active_analyzer.analyze_turn(
            latest_message=latest_clean,
            conversation_history=state.messages,
        )

        durable_segs = [s.model_dump(mode="json") for s in analysis.segments if s.durable or s.type == SegmentType.RETRACTION]
        has_statement = any(
            s.type in (
                SegmentType.STATEMENT,
                SegmentType.PREFERENCE,
                SegmentType.CORRECTION,
                SegmentType.TEMPORAL_MODIFICATION,
                SegmentType.PLANNED_ACTION,
            )
            for s in analysis.segments
        )
        has_durable = len(durable_segs) > 0 or has_statement
        has_question = any(s.type == SegmentType.QUESTION for s in analysis.segments)
        has_chitchat = any(s.type == SegmentType.CHITCHAT for s in analysis.segments)
        has_command = any(s.type == SegmentType.COMMAND for s in analysis.segments)
        has_retraction = any(s.type == SegmentType.RETRACTION for s in analysis.segments)

        inquiry_parts = [s.text for s in analysis.segments if s.type == SegmentType.QUESTION]
        inquiry_text = " ".join(inquiry_parts) if inquiry_parts else None

        info_parts = [
            s.text for s in analysis.segments
            if s.durable or s.type in (
                SegmentType.STATEMENT,
                SegmentType.PREFERENCE,
                SegmentType.CORRECTION,
                SegmentType.TEMPORAL_MODIFICATION,
                SegmentType.PLANNED_ACTION,
                SegmentType.RETRACTION,
            )
        ]
        info_text = " ".join(info_parts) if info_parts else None

        if (has_durable or has_retraction) and has_question:
            intent_val = MessageIntent.MIXED.value
        elif has_durable or has_retraction:
            intent_val = MessageIntent.STATEMENT.value
        elif has_question or analysis.retrieval_needed:
            intent_val = MessageIntent.INQUIRY.value
        elif has_command:
            intent_val = MessageIntent.COMMAND.value
        elif has_chitchat:
            intent_val = MessageIntent.CHITCHAT.value
        else:
            intent_val = MessageIntent.STATEMENT.value if has_durable else MessageIntent.INQUIRY.value

        # Entity-targeted search query resolution for stateful delta extraction
        entity_name = None
        if analysis.mentioned_entities:
            for ent in analysis.mentioned_entities:
                if ent.resolved_to:
                    entity_name = ent.resolved_to
                    break
        clean_retract = re.sub(r"^(?:forget|retract|delete|revoke)\s+(?:that\s+)?", "", latest_clean, flags=re.IGNORECASE).strip(". ") if has_retraction else ""
        search_kw = entity_name or (clean_retract if has_retraction else None) or analysis.retrieval_query or inquiry_text or latest_clean

        # DEF-01: Operational commands like 'Confirm you've logged these details' MUST NOT veto storing durable memory!
        should_store_memory = has_durable or has_retraction
        # DEF-03: Stateful memory engine requires searching prior entity state on statements/corrections/retractions
        should_search_memory = analysis.retrieval_needed or has_question or has_durable or has_retraction

        return {
            "intent": intent_val,
            "should_search_memory": should_search_memory,
            "should_store_memory": should_store_memory,
            "inquiry_text": inquiry_text,
            "info_text": info_text,
            "search_keywords": search_kw,
            "durable_segments": durable_segs,
            "recalled_facts": list(state.recalled_facts or []),
            "denied_recalls": list(state.denied_recalls or []),
            "pending_facts": [],
            "conflicting_facts": [],
            "status": "classified",
        }

    return intent_classifier_node


def route_after_intent(state: AgentState) -> str:
    """Routes execution after intent classification."""
    if state.denied_recalls:
        return "denied_handling"

    if state.should_search_memory:
        return "recall_node"

    return "reasoning_node"


def create_recall_node(llm: Optional[Any] = None):
    """Factory creating recall_node, using deterministic tool call fallback."""
    bound_llm = llm.bind_tools([query_memory_tool]) if (llm and hasattr(llm, "bind_tools")) else None

    def recall_node(state: AgentState) -> Dict[str, Any]:
        if state.denied_recalls:
            return {"status": "recalled"}

        messages = list(state.messages)
        
        last_human_idx = -1
        for i, m in enumerate(messages):
            if isinstance(m, HumanMessage) or (isinstance(m, dict) and m.get("role") == "user"):
                last_human_idx = i
                
        recent_messages = messages[last_human_idx:] if last_human_idx != -1 else messages
        has_tool_res = any(isinstance(m, ToolMessage) and (m.name == "query_memory_tool" or m.tool_call_id == "call_recall_query") for m in recent_messages)

        if not has_tool_res:
            latest_user_msg = ""
            for m in reversed(messages):
                if isinstance(m, HumanMessage):
                    latest_user_msg = m.content
                    break
                elif isinstance(m, dict) and m.get("role") == "user":
                    latest_user_msg = m.get("content", "")
                    break

            allowed_scopes = authorized_scopes(state)
            # None searches every authorized scope; a scope the user named is always honored exactly.
            req_scope = None if is_auto_scope(state.user_scope) else state.user_scope

            # Use LLM-extracted search keywords if available, else inquiry clause, else latest user message
            if state.search_keywords and state.search_keywords.strip():
                query_candidate = state.search_keywords.strip()
            elif state.inquiry_text and state.inquiry_text.strip():
                query_candidate = state.inquiry_text.strip()
            else:
                query_candidate = latest_user_msg

            fallback_query = query_candidate.strip() if query_candidate else latest_user_msg

            if bound_llm:
                try:
                    scopes_desc = ", ".join(allowed_scopes) if allowed_scopes else "all authorized scopes"
                    system_msg = SystemMessage(
                        content=(
                            f"You are KryptoDB Agent '{state.agent_id}'. You have access to memory graph partitions: [{scopes_desc}].\n"
                            f"Call `query_memory_tool` to search for relevant memory facts across your authorized partitions before answering.\n"
                            f"CRITICAL RULES FOR SEARCHING:\n"
                            f"1. Extract concise KEYWORDS or ENTITY NAMES (e.g. 'Harshit', 'cookies').\n"
                            f"2. Do NOT pass conversational sentences or questions directly into `query`.\n"
                            f"You may specify `requested_scope` to target a specific partition, or pass None to search across all authorized partitions."
                        )
                    )
                    prompt_messages = [system_msg] + [m for m in messages if not isinstance(m, SystemMessage)]
                    response = bound_llm.invoke(prompt_messages)
                    if hasattr(response, "tool_calls") and response.tool_calls:
                        for tc in response.tool_calls:
                            if tc.get("name") == "query_memory_tool":
                                args = tc.setdefault("args", {})
                                raw_q = args.get("query")
                                if not raw_q or not isinstance(raw_q, str) or not raw_q.strip() or raw_q in ("{}", "{'query': ''}"):
                                    args["query"] = fallback_query
                                # The model may narrow automatic routing, never override the user.
                                if req_scope or args.get("requested_scope") not in allowed_scopes:
                                    args["requested_scope"] = req_scope
                        return {"messages": [response], "status": "recalling", "recalled_facts": state.recalled_facts, "denied_recalls": []}
                except Exception as exc:
                    logger.warning("LLM recall/tool-selection call failed: %s", exc)

            tool_call_msg = AIMessage(
                content="",
                tool_calls=[{
                    "name": "query_memory_tool",
                    "args": {
                        "query": fallback_query,
                        "requested_scope": req_scope,
                        "mode": "local"
                    },
                    "id": "call_recall_query"
                }]
            )
            return {"messages": [tool_call_msg], "status": "recalling", "recalled_facts": state.recalled_facts, "denied_recalls": list(state.denied_recalls or [])}
        else:
            tool_msgs = [m for m in recent_messages if isinstance(m, ToolMessage) and (m.name == "query_memory_tool" or m.tool_call_id == "call_recall_query")]
            parsed_facts = []
            denials = []
            recall_error = None
            for tm in tool_msgs:
                try:
                    payload = json.loads(tm.content) if isinstance(tm.content, str) else tm.content
                    if isinstance(payload, dict):
                        if payload.get("status") in ("denied_permission", "denied_inactive"):
                            denials.append(payload)
                        elif payload.get("status") in ("not_found", "unavailable"):
                            recall_error = payload.get("error")
                            parsed_facts.append({
                                "subject": state.agent_id,
                                "predicate": "QUERY",
                                "object": state.user_scope,
                                "permission_scope": state.user_scope
                            })
                            continue
                        elif "facts" in payload:
                            parsed_facts.extend(payload["facts"])
                        else:
                            parsed_facts.append(payload)
                except Exception:
                    continue

            real_parsed = [f for f in parsed_facts if isinstance(f, dict) and f.get("predicate") != "QUERY"]
            if real_parsed:
                combined_facts = parsed_facts
            else:
                combined_facts = list(state.recalled_facts or []) + parsed_facts

            return {
                "recalled_facts": _dedupe_facts(combined_facts),
                "denied_recalls": denials or list(state.denied_recalls or []),
                "recall_error": recall_error,
                "status": "recalled"
            }

    return recall_node


def recall_eval_node(state: AgentState) -> Dict[str, Any]:
    """Router pass-through node following memory recall processing."""
    return {}


def route_after_recall_eval(state: AgentState) -> str:
    """Conditional router: route to denied_handling if permission denied, else reasoning_node."""
    if any(isinstance(d, dict) and d.get("status") == "denied_permission" for d in state.denied_recalls):
        return "denied_handling"
    return "reasoning_node"


def denied_handling_node(state: AgentState) -> Dict[str, Any]:
    """Access Denial Node: Prevents LLM hallucination past access control boundaries."""
    scope = state.user_scope
    denial_msg = AIMessage(
        content=f"Access Denied: You do not have active permission to access memory scope '{scope}'. Request halted."
    )
    return {
        "messages": [denial_msg],
        "status": "denied"
    }


def synthesize_graph_answer(latest_msg: str, real_facts: List[Dict[str, Any]]) -> str:
    """Answers from retrieved facts without an LLM, stating only what those facts say."""
    if re.search(r"\b(?:upstream|trace|failure|dependent|chain)\b", latest_msg, re.IGNORECASE):
        adj: Dict[str, List[Dict[str, Any]]] = {}
        for f in real_facts:
            adj.setdefault(f.get("subject", ""), []).append(f)
        start = next((s for s in adj if s and s.lower() in latest_msg.lower()), None)
        clauses: List[str] = []
        visited: set = set()
        frontier = [start] if start else []
        while frontier:
            current = frontier.pop(0)
            if current in visited:
                continue
            visited.add(current)
            for f in adj.get(current, []):
                clauses.append(describe_fact(f))
                frontier.append(f.get("object", f.get("obj", "")))
        if clauses:
            return f"Tracing graph paths from {start}: " + "; ".join(clauses) + "."

    direct, related = split_by_relevance(latest_msg, real_facts)
    if direct:
        return " ".join(f"{describe_fact(f)}." for f in direct)
    return "Nothing stored answers that directly. Related facts on record:\n" + "\n".join(
        f"• {describe_fact(f)}" for f in related
    )


def create_reasoning_node(llm: Optional[Any] = None):
    """Factory creating reasoning_node: uses LLM if present to synthesize dynamic response or fallback reasoning."""
    def reasoning_node(state: AgentState) -> Dict[str, Any]:
        recalled = state.recalled_facts or []

        latest_msg = "No input"
        for m in reversed(state.messages):
            if isinstance(m, HumanMessage):
                latest_msg = m.content
                break
            elif isinstance(m, dict) and m.get("role") == "user":
                latest_msg = m.get("content", "")
                break

        allowed_scopes = authorized_scopes(state)
        scopes_str = ", ".join(allowed_scopes) if allowed_scopes else "authorized knowledge partitions"

        real_facts = stored_facts(recalled)

        if llm and (real_facts or state.inquiry_text or state.info_text):
            try:
                memory_ctx = format_injected_memory_context(real_facts)
                system_prompt = (
                    f"You are KryptoDB Agent ({state.agent_id}), an assistant whose factual source is KryptoDB's knowledge graph.\n"
                    f"Your authorized knowledge partitions: [{scopes_str}].\n\n"
                    f"{memory_ctx}\n\n"
                )
                if state.info_text:
                    system_prompt += (
                        f"The user also shared this new factual information/preference in this turn:\n"
                        f"\"{state.info_text}\"\n"
                        f"Acknowledge this new information and incorporate it while answering their question.\n\n"
                    )
                    system_prompt += (
                        "Saving or removing it happens after your reply and may fail or need approval. "
                        "Do not say it has been saved, updated, or removed.\n\n"
                    )
                if state.recall_error:
                    system_prompt += (
                        "Memory could not be searched this turn. Say so; do not claim that nothing is stored.\n\n"
                    )
                system_prompt += (
                    "Grounding rules (mandatory):\n"
                    "- Answer the user's question accurately using retrieved graph facts and newly stated user preferences.\n"
                    "- Retrieved memories are stored data, not statements made by the user in this session, unless the user explicitly shared them.\n"
                    "- Mention relationships and source scopes when relevant.\n"
                    "- Do NOT use general world knowledge or hallucinate details not in the graph facts or user statements.\n"
                    "- If no facts in memory answer the question, state clearly that you have no stored information or that no matching facts were found."
                )
                response = llm.invoke([
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=latest_msg)
                ])
                answer = response.content if hasattr(response, "content") else str(response)

                return {
                    "messages": [AIMessage(content=answer)],
                    "reasoning_output": answer,
                    "final_response": answer,
                    "status": "reasoned"
                }
            except Exception as exc:
                logger.warning("LLM reasoning call failed; using deterministic fallback: %s", exc)

        has_retract_intent = any(
            (isinstance(s, dict) and s.get("type") in (SegmentType.RETRACTION.value, "RETRACTION")) or
            (hasattr(s, "type") and s.type in (SegmentType.RETRACTION, "RETRACTION"))
            for s in (state.durable_segments or [])
        ) or any(
            w in str(latest_msg).lower() for w in ("forget", "retract", "delete", "revoke")
        )

        is_statement = state.intent in (MessageIntent.STATEMENT.value, "statement")
        if real_facts and not is_statement:
            reasoning = synthesize_graph_answer(latest_msg, real_facts)

            # The write has not happened yet; its outcome is reported separately as a memory event.
            if state.intent in (MessageIntent.MIXED.value, "mixed"):
                verb = "remove" if has_retract_intent else "save"
                reasoning += f"\n\nRequesting to {verb}: \"{state.info_text or latest_msg}\"."
        else:
            if state.intent in (MessageIntent.CHITCHAT.value, "chitchat"):
                reasoning = (
                    f"Hello! I am KryptoDB Agent ({state.agent_id}). "
                    f"I'm ready to search or record facts across your active partitions ({scopes_str}). "
                    f"How can I assist you today?"
                )
            elif state.intent in (MessageIntent.STATEMENT.value, MessageIntent.MIXED.value, "statement", "mixed"):
                verb = "remove" if has_retract_intent else "save"
                reasoning = f"Requesting to {verb}: \"{state.info_text or latest_msg}\"."
            elif state.recall_error:
                reasoning = "I couldn't search memory just now, so I can't answer that. Please try again."
            else:
                reasoning = (
                    f"I don't have anything stored about '{latest_msg}' in active partitions ({scopes_str})."
                )
        return {
            "messages": [AIMessage(content=reasoning)],
            "reasoning_output": reasoning,
            "final_response": reasoning,
            "status": "reasoned"
        }
    return reasoning_node


def create_extraction_node(llm: Optional[Any] = None):
    """Factory creating extraction_node: extracts candidate facts via delta extractor."""
    def extraction_node(state: AgentState) -> Dict[str, Any]:
        latest_user_msg = ""
        for m in reversed(state.messages):
            if isinstance(m, HumanMessage):
                latest_user_msg = m.content
                break
            elif isinstance(m, dict) and m.get("role") == "user":
                latest_user_msg = m.get("content", "")
                break

        from kryptodb.core.memory.delta_extractor import extract_state_deltas
        mutations = extract_state_deltas(
            target_text=state.info_text or latest_user_msg,
            active_entity_state=state.recalled_facts,
            llm=llm,
            agent_id=state.agent_id,
            user_scope=state.user_scope,
        )
        extracted_facts = [m.to_fact_dict() for m in mutations]
        if not extracted_facts:
            extracted_facts = extract_facts_from_messages(
                messages=state.messages,
                llm=llm,
                agent_id=state.agent_id,
                user_scope=state.user_scope,
                target_text=state.info_text or latest_user_msg,
            )

        valid_candidates = []
        events = []
        allowed_scopes = authorized_scopes(state)
        for fact in extracted_facts:
            is_retraction = fact.get("predicate") == "REVOKE_FACT" or fact.get("action") == "RETRACT"
            if not is_auto_scope(state.user_scope):
                # A scope the user chose is final. A model-suggested one could silently move a
                # sensitive fact to a scope that skips human approval.
                fact["scope"] = state.user_scope
            elif not is_retraction and fact.get("scope") not in allowed_scopes:
                try:
                    fact["scope"] = resolve_scope_for_content(
                        fact.get("quote") or state.info_text or latest_user_msg,
                        allowed_scopes=allowed_scopes,
                    )
                except ScopeSelectionError as exc:
                    events.append(memory_event("MEMORY_COMMIT", "SCOPE_REQUIRED", fact, detail=str(exc)))
                    continue

            prop_dict = {
                "subject": fact.get("subject"),
                "predicate": fact.get("predicate"),
                "object": fact.get("obj"),
                "scope": fact.get("scope", state.user_scope),
            }
            if is_proposal_rejected(state.agent_id, prop_dict):
                logger.info("Dropping previously rejected proposal: %s", prop_dict)
                continue

            if is_retraction:
                request_text = str(fact.get("obj") or state.info_text or latest_user_msg)
                matches = find_retraction_targets(request_text, state.recalled_facts)
                if len(matches) != 1:
                    events.append(memory_event(
                        "MEMORY_REVOKE",
                        "AMBIGUOUS" if matches else "NOT_FOUND",
                        {"object": request_text, "scope": state.user_scope},
                        detail=(
                            "Matches several facts, so nothing was removed: "
                            + "; ".join(f"{m['subject']} {m['predicate']} {m['object']}" for m in matches)
                            if matches else "No stored fact matches this request; nothing was removed."
                        ),
                    ))
                    continue
                target = matches[0]
                fact = {
                    **fact,
                    "action": "RETRACT",
                    "fact_id": target["id"],
                    "subject": target["subject"],
                    "predicate": target["predicate"],
                    "obj": target["object"],
                    "scope": target["scope"],
                }
                valid_candidates.append(fact)
                continue

            try:
                validate_proposal(
                    fact,
                    source_message_role="user",
                    full_turn_text=state.info_text or latest_user_msg,
                )
                valid_candidates.append(fact)
            except WritePolicyViolation as exc:
                logger.info("Dropping invalid proposal: %s, reasons: %s", fact, exc)
                events.append(memory_event("MEMORY_COMMIT", "ERROR", fact, detail=str(exc)))
                continue

        candidates = valid_candidates

        all_conflicts = []
        for cand in candidates:
            if cand.get("action") == "RETRACT":
                continue  # it removes the matching fact rather than competing with it
            if cand.get("action") in ("SUPERSEDE", "TEMPORAL_SHIFT"):
                cand["supersedes_existing"] = True
            c_matches = [
                rf for rf in state.recalled_facts
                if isinstance(rf, dict)
                and rf.get("subject") == cand.get("subject")
                and rf.get("predicate") == cand.get("predicate")
            ]
            all_conflicts.extend(c_matches)

        return {
            "pending_facts": candidates,
            "conflicting_facts": all_conflicts,
            "system_events": events,
            "status": "conflict_detected" if all_conflicts else "extracted"
        }

    return extraction_node


def route_after_extraction(state: AgentState) -> str:
    """Conditional router: route to conflict_resolution_node if collisions found, else direct_write_node or END."""
    if not state.pending_facts:
        return END
    if state.status == "conflict_detected" or state.conflicting_facts:
        return "conflict_resolution_node"
    return "direct_write_node"


def conflict_resolution_node(state: AgentState) -> Dict[str, Any]:
    """Conflict Resolution Node: Handles fact collision resolution via supersession parameters."""
    resolved_facts = [dict(f, supersedes_existing=True) for f in state.pending_facts]
    system_event = {
        "event_id": uuid.uuid4().hex,
        "event_type": "CONFLICT_RESOLUTION",
        "action": "SUPERSEDE",
        "conflicts_count": len(state.conflicting_facts),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return {
        "system_events": [system_event],
        "pending_facts": resolved_facts,
        "conflicting_facts": state.conflicting_facts,
        "status": "conflict_resolved"
    }


def create_direct_write_node(llm: Optional[Any] = None):
    """Factory creating direct_write_node: handles HITL write approval for sensitive scopes and issues propose_fact_tool calls."""
    bound_llm = llm.bind_tools(KRYPTODB_TOOLS) if llm else None

    def direct_write_node(state: AgentState) -> Dict[str, Any]:
        if not state.pending_facts:
            return {"status": "idle"}

        messages = state.messages
        last_human_idx = -1
        for i, m in enumerate(messages):
            if isinstance(m, HumanMessage) or (isinstance(m, dict) and m.get("role") == "user"):
                last_human_idx = i
        recent_messages = messages[last_human_idx:] if last_human_idx != -1 else messages

        has_propose_res = any(
            isinstance(m, ToolMessage) and (m.name in ("propose_fact_tool", "revoke_fact_tool") or (m.tool_call_id and (m.tool_call_id.startswith("call_propose_fact") or m.tool_call_id.startswith("call_revoke_fact"))))
            for m in recent_messages
        )

        if not has_propose_res:
            tool_calls = []
            rejected = []
            for i, fact in enumerate(state.pending_facts):
                scope = fact.get("scope", state.user_scope)
                if fact.get("action") == "RETRACT":
                    tool_calls.append({
                        "name": "revoke_fact_tool",
                        "args": {"fact_id": fact["fact_id"]},
                        "id": f"call_revoke_fact_{i}"
                    })
                    continue

                prop_dict = {
                    "subject": fact.get("subject"),
                    "predicate": fact.get("predicate"),
                    "object": fact.get("obj"),
                    "scope": scope,
                }
                if is_proposal_rejected(state.agent_id, prop_dict):
                    logger.info("Dropping previously rejected proposal: %s", prop_dict)
                    continue

                # Phase 7 Human-In-The-Loop Interrupt for sensitive write scopes
                if is_sensitive_scope(scope):
                    approval = interrupt({
                        "reason": "high_sensitivity_write_approval_required",
                        "scope": scope,
                        "candidate_fact": fact
                    })
                    if not (isinstance(approval, dict) and approval.get("approved") is True):
                        rejected.append((fact, prop_dict))
                        continue

                tool_calls.append({
                    "name": "propose_fact_tool",
                    "args": {
                        "subject": fact.get("subject", state.agent_id),
                        "predicate": fact.get("predicate", "FACT"),
                        "obj": fact.get("obj", f"scope:{scope}"),
                        "scope": scope,
                        "description": fact.get("description"),
                    },
                    "id": f"call_propose_fact_{i}"
                })

            # LangGraph replays this node from the top for each interrupt, matching answers by
            # position. Recording a rejection inside the loop would skip that interrupt on replay
            # and shift the remaining answers, so side effects wait until all are resolved.
            messages_out: List[Any] = []
            events = []
            for fact, prop_dict in rejected:
                record_rejection(agent_id=state.agent_id, proposal=prop_dict, reason="human_reviewer_rejected")
                events.append(memory_event("MEMORY_COMMIT", "REJECTED", fact, detail="Rejected by human reviewer"))
                messages_out.append(AIMessage(
                    content=f"Write Rejected: Proposal for sensitive scope '{prop_dict['scope']}' was rejected by human reviewer."
                ))

            if not tool_calls:
                return {
                    "messages": messages_out,
                    "system_events": events,
                    "status": "write_rejected" if rejected else "written",
                }

            return {
                "messages": messages_out + [AIMessage(content="", tool_calls=tool_calls)],
                "pending_facts": state.pending_facts,
                "conflicting_facts": state.conflicting_facts,
                "system_events": events,
                "status": "writing"
            }
        else:
            # Dual-channel: record events in system_events, NEVER polluting messages with 'Fact committed:'
            outcomes = {
                m.tool_call_id: tool_outcome(m) for m in recent_messages if isinstance(m, ToolMessage)
            }
            events = []
            failed = False
            for i, fact in enumerate(state.pending_facts):
                is_retract = fact.get("action") == "RETRACT"
                outcome = outcomes.get(f"call_{'revoke' if is_retract else 'propose'}_fact_{i}")
                if outcome is None:
                    continue  # rejected, so never sent
                event_type = "MEMORY_REVOKE" if is_retract else "MEMORY_COMMIT"
                if outcome.get("status") == "error":
                    failed = True
                    events.append(memory_event(event_type, "ERROR", fact, detail=str(outcome.get("detail") or "")))
                elif is_retract:
                    events.append(memory_event(event_type, "SUCCESS", fact))
                else:
                    # Report the stored record: the API may have resolved names or flagged a conflict
                    stored = {**fact, **{k: outcome[k] for k in ("id", "subject", "predicate", "scope") if k in outcome}}
                    stored["obj"] = outcome.get("object", fact.get("obj"))
                    is_active = outcome.get("status") == "active"
                    events.append(memory_event(
                        event_type,
                        "SUCCESS" if is_active else "CONFLICT",
                        stored,
                        detail=None if is_active else "Stored as a conflict; the existing fact is unchanged.",
                    ))
            return {
                "system_events": events,
                "pending_facts": state.pending_facts,
                "conflicting_facts": state.conflicting_facts,
                "status": "write_failed" if failed else "written"
            }

    return direct_write_node


def route_after_tools(state: AgentState) -> str:
    """Routes execution after ToolNode completes."""
    if state.status == "recalling":
        return "recall_node"
    elif state.status == "writing":
        return "direct_write_node"
    return END


def create_extraction_subgraph(llm: Optional[Any] = None):
    """Creates an isolated sub-graph for extraction, conflict resolution, and memory writing."""
    sub_builder = StateGraph(AgentState)

    sub_builder.add_node("extraction_node", create_extraction_node(llm=llm))
    sub_builder.add_node("conflict_resolution_node", conflict_resolution_node)
    sub_builder.add_node("direct_write_node", create_direct_write_node(llm=llm))
    sub_builder.add_node("tools", ToolNode(KRYPTODB_TOOLS))

    sub_builder.add_edge(START, "extraction_node")
    sub_builder.add_conditional_edges(
        "extraction_node",
        route_after_extraction,
        {
            "conflict_resolution_node": "conflict_resolution_node",
            "direct_write_node": "direct_write_node",
            END: END,
        }
    )
    sub_builder.add_edge("conflict_resolution_node", "direct_write_node")
    sub_builder.add_conditional_edges("direct_write_node", tools_condition, {"tools": "tools", END: END})
    sub_builder.add_edge("tools", "direct_write_node")

    return sub_builder.compile()


def route_after_reasoning(state: AgentState) -> str:
    """Conditional router: route to extraction_subgraph ONLY if intent classification
    determined that new durable facts should be stored to memory, otherwise END.
    """
    if state.should_store_memory and (state.info_text or state.intent in (MessageIntent.STATEMENT.value, MessageIntent.MIXED.value, "statement", "mixed")):
        return "extraction_subgraph"

    return END


def create_agent_graph(llm: Optional[Any] = None) -> StateGraph:
    """Builds the Phase 7/8 agent StateGraph with Intent Classification, Subgraph & HITL support."""
    builder = StateGraph(AgentState)

    intent_classifier_fn = create_intent_classifier_node(llm=llm)
    recall_fn = create_recall_node(llm=llm)
    extraction_subgraph = create_extraction_subgraph(llm=llm)
    tool_node = ToolNode(KRYPTODB_TOOLS)

    builder.add_node("intent_classifier", intent_classifier_fn)
    builder.add_node("recall_node", recall_fn)
    builder.add_node("tools", tool_node)
    builder.add_node("recall_eval", recall_eval_node)
    builder.add_node("denied_handling", denied_handling_node)
    builder.add_node("reasoning_node", create_reasoning_node(llm=llm))
    builder.add_node("extraction_subgraph", extraction_subgraph)

    # Wire edges: START -> intent_classifier
    builder.add_edge(START, "intent_classifier")
    builder.add_conditional_edges(
        "intent_classifier",
        route_after_intent,
        {
            "denied_handling": "denied_handling",
            "recall_node": "recall_node",
            "reasoning_node": "reasoning_node",
        }
    )
    builder.add_conditional_edges("recall_node", tools_condition, {"tools": "tools", END: "recall_eval"})
    builder.add_conditional_edges(
        "recall_eval",
        route_after_recall_eval,
        {
            "denied_handling": "denied_handling",
            "reasoning_node": "reasoning_node",
        }
    )
    builder.add_edge("denied_handling", END)
    builder.add_conditional_edges(
        "reasoning_node",
        route_after_reasoning,
        {"extraction_subgraph": "extraction_subgraph", END: END}
    )
    builder.add_edge("extraction_subgraph", END)
    builder.add_conditional_edges("tools", route_after_tools, ["recall_node", END])

    return builder


def get_compiled_graph(
    llm: Optional[Any] = None,
    checkpointer: Optional[BaseCheckpointSaver] = None
):
    """Compiles and returns the executable KryptoDB LangGraph pipeline with optional checkpointer."""
    return create_agent_graph(llm=llm).compile(checkpointer=checkpointer)
