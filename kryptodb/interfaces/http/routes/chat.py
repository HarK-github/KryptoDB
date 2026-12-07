"""HTTP and WebSocket endpoints for LangGraph Agent Activity and Chat streaming."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
import uuid
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

load_dotenv()

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from kryptodb.agent_runtime.langgraph.facts import describe_failures
from kryptodb.core.message_text import message_text
from kryptodb.core.context import RequestContext
from kryptodb.core.identity.authentication import authenticator
from kryptodb.core.identity.policy import PolicyDeniedError, policy_engine
from kryptodb.core.memory.delta_extractor import is_auto_scope
from kryptodb.infrastructure.audit_ledger import audit_ledger
from kryptodb.interfaces.http.middleware.context import (
    authorize_or_403,
    build_context_from_claims,
    require_admin_context,
    require_context,
)

logger = logging.getLogger("kryptodb.interfaces.http.routes.chat")

router = APIRouter(tags=["Agent Chat"])

try:
    from langgraph.types import Command
except ImportError:
    Command = None


# ── Active LLM & Model Registry ─────────────────────────────────────────────

ACTIVE_LLM_MODEL = os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite")
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")


def get_active_llm():
    global ACTIVE_LLM_MODEL
    if ACTIVE_LLM_MODEL == "deterministic-engine":
        return None

    if ACTIVE_LLM_MODEL.startswith("gemini"):
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            return ChatGoogleGenerativeAI(model=ACTIVE_LLM_MODEL, google_api_key=api_key)
        except Exception as exc:
            logger.warning("Failed to instantiate Gemini model '%s': %s", ACTIVE_LLM_MODEL, exc)
            return None

    if ACTIVE_LLM_MODEL.startswith("gpt-"):
        try:
            from langchain_openai import ChatOpenAI
            return ChatOpenAI(model=ACTIVE_LLM_MODEL, max_retries=6)  # rate limits: wait rather than answer without the LLM
        except Exception as exc:
            logger.warning("Failed to instantiate OpenAI model '%s': %s", ACTIVE_LLM_MODEL, exc)
            return None

    installed_models = []
    try:
        req = urllib.request.Request(f"{OLLAMA_BASE_URL}/api/tags", headers={"User-Agent": "KryptoDB"})
        with urllib.request.urlopen(req, timeout=2) as response:
            if response.status == 200:
                data = json.loads(response.read().decode())
                installed_models = [m["name"] for m in data.get("models", []) if "embed" not in m["name"]]
    except Exception as err:
        logger.debug("Could not query Ollama tags: %s", err)

    target_model = ACTIVE_LLM_MODEL
    if installed_models and target_model not in installed_models:
        matched = [m for m in installed_models if target_model in m or m.startswith(target_model)]
        if matched:
            target_model = matched[0]
        else:
            tool_capable = sorted([m for m in installed_models if "qwen" in m or "llama" in m or "mistral" in m], reverse=True)
            target_model = tool_capable[0] if tool_capable else installed_models[0]
        logger.info("Requested model '%s' not pulled in Ollama. Auto-selected '%s'.", ACTIVE_LLM_MODEL, target_model)
        ACTIVE_LLM_MODEL = target_model

    try:
        try:
            from langchain_ollama import ChatOllama
        except ImportError:
            from langchain_community.chat_models import ChatOllama
        return ChatOllama(model=target_model, base_url=OLLAMA_BASE_URL)
    except Exception as exc:
        logger.warning("Failed to instantiate ChatOllama model '%s': %s", target_model, exc)
        return None


# ── Durable Checkpointer ───────────────────────────────────────────────────

_agent_checkpointer = None


def get_agent_checkpointer():
    global _agent_checkpointer
    if _agent_checkpointer is None:
        try:
            import sqlite3
            from langgraph.checkpoint.sqlite import SqliteSaver
            db_path = os.environ.get("KRYPTODB_CHECKPOINT_DB", "data/checkpointer.sqlite")
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
            conn = sqlite3.connect(db_path, check_same_thread=False)
            _agent_checkpointer = SqliteSaver(conn)
            _agent_checkpointer.setup()
        except Exception as exc:
            logger.warning("SqliteSaver unavailable (%s); falling back to MemorySaver (non-durable).", exc)
            try:
                from langgraph.checkpoint.memory import MemorySaver
                _agent_checkpointer = MemorySaver()
            except Exception as inner_exc:
                logger.error("Could not initialize MemorySaver: %s", inner_exc)
                return None
    return _agent_checkpointer


# ── Schemas ────────────────────────────────────────────────────────────────

class AgentChatRequest(BaseModel):
    agent_id: str
    user_scope: str = "AUTO"
    message: str
    thread_id: Optional[str] = None


class AgentApproveRequest(BaseModel):
    thread_id: str
    approved: bool


class ModelConfigChange(BaseModel):
    model: str


# ── Agent runs (shared by HTTP, WebSocket and approval) ────────────────────

PENDING_APPROVAL_MESSAGE = (
    "Pending Human Approval: This memory write involves sensitive information and requires human authorization."
)


def _thread_config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def _authorize_thread(context: RequestContext, values: Dict[str, Any], action: str) -> None:
    """Raises PolicyDeniedError unless the caller may use an existing thread.

    Only admins may open another principal's thread, or one that predates tenant tracking.
    """
    if not values or context.role == "admin":
        return
    owner = (values.get("tenant_id"), values.get("agent_id"))
    if owner != (context.tenant_id, context.agent_id):
        audit_ledger.append(
            actor=context.agent_id,
            action=action,
            tenant_id=context.tenant_id,
            scope=",".join(sorted(context.active_scopes)),
            outcome="denied",
            target_id="thread_owner_mismatch",
        )
        raise PolicyDeniedError("This chat thread belongs to another agent")


def _authorize_turn(
    context: RequestContext, requested_agent: Optional[str], requested_scope: Optional[str], values: Dict[str, Any]
) -> tuple[str, str]:
    """Authorizes one chat message and returns the (agent_id, user_scope) to run it with."""
    auto = is_auto_scope(requested_scope)
    policy_engine.authorize(
        context,
        "chat:write",
        target_agent_id=requested_agent or None,
        target_scopes=None if auto else [requested_scope],
        audit_ledger=audit_ledger,
    )
    _authorize_thread(context, values, "chat:write")
    # Only admins may speak for another agent; a wildcard-scope key is still one agent.
    agent_id = requested_agent if (context.role == "admin" and requested_agent) else context.agent_id
    if values and (values.get("tenant_id"), values.get("agent_id")) != (context.tenant_id, agent_id):
        # Continuing would hand the earlier conversation to a new owner.
        raise PolicyDeniedError("This chat thread belongs to another agent; start a new thread")
    return agent_id, "AUTO" if auto else requested_scope.strip()


def _turn_input(message: str, agent_id: str, tenant_id: str, user_scope: str) -> Dict[str, Any]:
    """Input for a new turn. Per-turn fields are cleared because the checkpointer keeps old values."""
    from langchain_core.messages import HumanMessage
    from kryptodb.core.memory.sensitive import without_credentials

    return {
        "messages": [HumanMessage(content=without_credentials(message))],
        "agent_id": agent_id,
        "tenant_id": tenant_id,
        "user_scope": user_scope,
        "recalled_facts": [],
        "denied_recalls": [],
        "pending_facts": [],
        "conflicting_facts": [],
        "durable_segments": [],
        "inquiry_text": None,
        "info_text": None,
        "search_keywords": None,
        "reasoning_output": None,
        "final_response": None,
        "recall_error": None,
        "status": "initialized",
    }


def _run_as(context: RequestContext, api_key: str, agent_id: str, tenant_id: str, fn: Any) -> Any:
    """Runs fn with the caller's credentials bound. Call inside the worker thread."""
    from kryptodb.agent_runtime.langgraph.credentials import AgentCredentials, use_credentials

    credentials = AgentCredentials(
        api_key=api_key,
        agent_id=agent_id,
        tenant_id=tenant_id,
        scopes=frozenset({"*"}) if context.is_system else frozenset(context.active_scopes),
    )
    with use_credentials(credentials):
        return fn()


def _pending_approvals(snapshot: Any) -> List[Any]:
    return [intr.value for task in (snapshot.tasks or ()) for intr in (task.interrupts or ())]


def _new_events(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Write and revoke outcomes recorded since `before`.

    The stored list covers the whole thread and also holds internal routing notes, which are
    logged before a write is attempted and so must not be presented as results.
    """
    seen = {e.get("event_id") for e in before.get("system_events") or []}
    return [e for e in after.get("system_events") or [] if e["event_type"].startswith("MEMORY_") and e.get("event_id") not in seen]


def _bearer_token(request: Request) -> str:
    """The token require_context has already verified for this request."""
    return request.headers["authorization"].split(" ", 1)[1].strip()


# ── HTTP Endpoints ─────────────────────────────────────────────────────────

@router.get("/models")
def list_available_models(context: RequestContext = Depends(require_context)):
    """Returns active model, Ollama URL, and detected/available LLM models."""
    authorize_or_403(context, "chat:read", audit_ledger=audit_ledger)
    global ACTIVE_LLM_MODEL
    ollama_models = []
    try:
        req = urllib.request.Request(f"{OLLAMA_BASE_URL}/api/tags", headers={"User-Agent": "KryptoDB"})
        with urllib.request.urlopen(req, timeout=2) as response:
            if response.status == 200:
                data = json.loads(response.read().decode())
                ollama_models = [m["name"] for m in data.get("models", [])]
    except Exception:
        pass

    defaults = [
        "gemini-3.5-flash-lite",
        "gemini-1.5-flash",
        "gemini-2.0-flash",
        "gemini-1.5-pro",
        "llama3.2",
        "llama3.1",
        "mistral",
        "qwen2.5",
        "gpt-4o-mini",
        "deterministic-engine",
    ]
    all_models = list(dict.fromkeys(ollama_models + defaults))

    return {
        "active_model": ACTIVE_LLM_MODEL,
        "ollama_url": OLLAMA_BASE_URL,
        "available_models": all_models,
    }


@router.post("/config/model")
def set_active_model(cfg: ModelConfigChange, context: RequestContext = Depends(require_admin_context)):
    """Dynamically switch the active LLM model."""
    global ACTIVE_LLM_MODEL
    ACTIVE_LLM_MODEL = cfg.model.strip()
    logger.info("Active LLM model set to: %s", ACTIVE_LLM_MODEL)
    return {"status": "success", "active_model": ACTIVE_LLM_MODEL}


@router.get("/chat/{thread_id}/history")
def get_chat_history(thread_id: str, context: RequestContext = Depends(require_context)):
    """Retrieve checkpointed conversation history with strict thread-owner enforcement."""
    authorize_or_403(context, "chat:read", audit_ledger=audit_ledger)
    from kryptodb.agent_runtime.langgraph.graph import get_compiled_graph

    graph = get_compiled_graph(checkpointer=get_agent_checkpointer())
    snapshot = graph.get_state(_thread_config(thread_id))
    values = snapshot.values or {}
    try:
        _authorize_thread(context, values, "chat:read")
    except PolicyDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    messages = []
    for m in values.get("messages", []):
        # Tool calls and tool results are internal, not part of the conversation
        if m.type in ("human", "ai") and message_text(m):
            messages.append({"role": "user" if m.type == "human" else "agent", "content": message_text(m)})

    return {
        "thread_id": thread_id,
        "messages": messages,
        "status": values.get("status", "idle"),
        "pending_facts": values.get("pending_facts", []),
        "pending_interrupts": _pending_approvals(snapshot),
    }


@router.post("/agent/chat")
async def agent_chat(req: AgentChatRequest, request: Request, context: RequestContext = Depends(require_context)):
    """Invoke or continue conversation with the KryptoDB Agent Graph."""
    from kryptodb.agent_runtime.langgraph.graph import get_compiled_graph

    thread_id = req.thread_id or f"session_{uuid.uuid4().hex}"
    config = _thread_config(thread_id)
    graph = get_compiled_graph(llm=get_active_llm(), checkpointer=get_agent_checkpointer())

    before = await asyncio.to_thread(graph.get_state, config)
    try:
        agent_id, user_scope = _authorize_turn(context, req.agent_id, req.user_scope, before.values)
    except PolicyDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if _pending_approvals(before):
        # New input would discard the paused write without anyone deciding on it
        raise HTTPException(status_code=409, detail="A memory write in this thread is waiting for approval.")

    turn = _turn_input(req.message, agent_id, context.tenant_id, user_scope)
    try:
        await asyncio.to_thread(
            _run_as, context, _bearer_token(request), agent_id, context.tenant_id,
            lambda: graph.invoke(turn, config=config),
        )
        after = await asyncio.to_thread(graph.get_state, config)
    except Exception as exc:
        logger.exception("Error in agent_chat")
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    values = after.values
    pending = _pending_approvals(after)
    events = _new_events(before.values, values)
    reply = (
        values.get("final_response")
        or values.get("reasoning_output")
        or (PENDING_APPROVAL_MESSAGE if pending else _last_agent_text(values))
    )
    return {
        "thread_id": thread_id,
        "status": "pending_approval" if pending else values.get("status", "completed"),
        "agent_response": "\n\n".join(filter(None, (reply, describe_failures(events)))),
        "reasoning": values.get("reasoning_output"),
        "recalled_facts": values.get("recalled_facts", []),
        "denied_recalls": values.get("denied_recalls", []),
        "pending_facts": values.get("pending_facts", []),
        "system_events": events,
        "pending_interrupts": pending,
    }


def _last_agent_text(values: Dict[str, Any]) -> str:
    return next((message_text(m) for m in reversed(values.get("messages", [])) if m.type == "ai" and message_text(m)), "")


@router.post("/agent/approve")
async def agent_approve(
    req: AgentApproveRequest, request: Request, context: RequestContext = Depends(require_admin_context)
):
    """Resume agent execution following HITL write approval or rejection."""
    if context.role != "admin":
        # require_admin_context also admits keys granted the "*" permission, which are still agents
        raise HTTPException(status_code=403, detail="Approving memory writes requires an admin key")
    if Command is None:
        raise HTTPException(status_code=500, detail="LangGraph is not available")
    from kryptodb.agent_runtime.langgraph.graph import get_compiled_graph

    config = _thread_config(req.thread_id)
    graph = get_compiled_graph(checkpointer=get_agent_checkpointer())

    before = await asyncio.to_thread(graph.get_state, config)
    if not _pending_approvals(before):
        raise HTTPException(status_code=409, detail="No memory write in this thread is waiting for approval.")

    # The write runs with the approver's key, in the tenant that owns the thread
    owner_tenant = before.values.get("tenant_id") or context.tenant_id
    try:
        await asyncio.to_thread(
            _run_as, context, _bearer_token(request), before.values["agent_id"], owner_tenant,
            lambda: graph.invoke(Command(resume={"approved": req.approved}), config=config),
        )
        after = await asyncio.to_thread(graph.get_state, config)
    except Exception as exc:
        logger.exception("Error in agent_approve")
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    pending = _pending_approvals(after)
    return {
        "thread_id": req.thread_id,
        "status": "pending_approval" if pending else after.values.get("status", "completed"),
        "agent_response": PENDING_APPROVAL_MESSAGE if pending else _last_agent_text(after.values),
        "approved": req.approved,
        "pending_facts": after.values.get("pending_facts", []),
        "system_events": _new_events(before.values, after.values),
        "pending_interrupts": pending,
    }


# ── WebSocket Streaming ────────────────────────────────────────────────────

@router.websocket("/chat/{thread_id}/stream")
async def chat_stream_websocket(websocket: WebSocket, thread_id: str):
    """Authenticated live event stream WebSocket bound to token claims & PolicyEngine."""
    auth_header = websocket.headers.get("authorization") or ""
    token = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else websocket.query_params.get("token")
    claims = authenticator.verify_token(token) if token else None
    if not claims:
        # Browsers only see a close code sent after the handshake; without it they would keep retrying
        await websocket.accept()
        await websocket.close(code=4401)
        return

    ws_context = build_context_from_claims(claims)
    await websocket.accept()
    logger.info("WebSocket client connected for thread: %s (agent=%s)", thread_id, ws_context.agent_id)

    from kryptodb.agent_runtime.langgraph.graph import get_compiled_graph

    from kryptodb.agent_runtime.langgraph.facts import stored_facts

    config = _thread_config(thread_id)

    try:
        while True:
            data = await websocket.receive_json()
            # Rebuilt per message so a model switch applies to connections that are already open
            graph = get_compiled_graph(llm=get_active_llm(), checkpointer=get_agent_checkpointer())
            before = await asyncio.to_thread(graph.get_state, config)
            try:
                agent_id, user_scope = _authorize_turn(
                    ws_context, data.get("agent_id"), data.get("user_scope"), before.values
                )
            except PolicyDeniedError as exc:
                await websocket.send_json({
                    "type": "denied",
                    "status": "denied",
                    "detail": str(exc),
                })
                continue
            if _pending_approvals(before):
                await websocket.send_json({
                    "type": "error",
                    "message": "A memory write in this thread is waiting for approval. "
                               "An admin must approve or reject it before you continue here.",
                })
                continue

            turn = _turn_input(data.get("message", ""), agent_id, ws_context.tenant_id, user_scope)
            active_llm = get_active_llm()
            if active_llm is None and ACTIVE_LLM_MODEL != "deterministic-engine":
                await websocket.send_json({
                    "type": "agent_status",
                    "status": f"Warning: LLM '{ACTIVE_LLM_MODEL}' is unavailable (missing API key or unreachable). Using deterministic fallback.",
                })

            try:
                loop = asyncio.get_running_loop()
                queue: asyncio.Queue = asyncio.Queue()
                _SENTINEL = object()

                def _produce_stream():
                    try:
                        def _iter():
                            for item in graph.stream(turn, config, stream_mode=["messages", "updates"]):
                                loop.call_soon_threadsafe(queue.put_nowait, ("item", item))
                        _run_as(ws_context, token, agent_id, ws_context.tenant_id, _iter)
                    except Exception as exc:
                        loop.call_soon_threadsafe(queue.put_nowait, ("exc", exc))
                    finally:
                        loop.call_soon_threadsafe(queue.put_nowait, ("done", _SENTINEL))

                producer_task = asyncio.create_task(asyncio.to_thread(_produce_stream))
                while True:
                    kind, payload_item = await queue.get()
                    if kind == "done":
                        break
                    if kind == "exc":
                        raise payload_item
                    mode, payload = payload_item
                    if mode == "messages":
                        tok, metadata = payload
                        msg_class = type(tok).__name__
                        if msg_class not in ("AIMessageChunk", "AIMessage"):
                            continue
                        message_node = metadata.get("langgraph_node") if isinstance(metadata, dict) else None
                        if message_node not in ("reasoning_node", "denied_handling"):
                            continue
                        await websocket.send_json({
                            "type": "agent_token",
                            "content": message_text(tok),
                            "is_chunk": msg_class == "AIMessageChunk",
                        })
                    elif mode == "updates":
                        for node_name, state_update in payload.items():
                            if node_name == "__interrupt__":
                                continue  # reported below from the saved state
                            if node_name == "intent_classifier" and isinstance(state_update, dict):
                                intent_val = state_update.get("intent", "inquiry")
                                should_search = state_update.get("should_search_memory", True)
                                should_store = state_update.get("should_store_memory", False)
                                inq_t = state_update.get("inquiry_text")
                                inf_t = state_update.get("info_text")
                                extra = ""
                                if inq_t and inf_t:
                                    extra = f" [Inquiry: \"{inq_t}\" | Info: \"{inf_t}\"]"
                                elif inq_t:
                                    extra = f" [Inquiry: \"{inq_t}\"]"
                                elif inf_t:
                                    extra = f" [Info: \"{inf_t}\"]"
                                await websocket.send_json({
                                    "type": "agent_status",
                                    "status": f"Intent detected: {intent_val} (search={should_search}, store={should_store}){extra}"
                                })
                            elif node_name != "tools":
                                await websocket.send_json({"type": "agent_status", "status": f"Executing step: {node_name}..."})
                            if isinstance(state_update, dict):
                                _msgs = state_update.get("messages") or []
                                if not isinstance(_msgs, (list, tuple)):
                                    _msgs = [_msgs]
                                for _m in _msgs:
                                    if hasattr(_m, "tool_calls") and _m.tool_calls:
                                        for tc in _m.tool_calls:
                                            args_str = json.dumps(tc.get("args", {}))
                                            await websocket.send_json({
                                                "type": "agent_status",
                                                "status": f"Calling tool `{tc.get('name')}` with args: {args_str}",
                                            })
                                if node_name in ("reasoning_node", "denied_handling"):
                                    update_messages = state_update.get("messages") or []
                                    if not isinstance(update_messages, (list, tuple)):
                                        update_messages = [update_messages]
                                    for update_message in reversed(update_messages):
                                        is_dict = isinstance(update_message, dict)
                                        content = message_text(update_message.get("content") if is_dict else update_message)
                                        if content:
                                            await websocket.send_json({
                                                "type": "agent_token",
                                                "content": content,
                                                "is_chunk": False,
                                            })
                                            break
                                # Later nodes echo these fields, so report them once, from the recall step
                                recalled = stored_facts(state_update.get("recalled_facts") or [])
                                if node_name == "recall_node" and state_update.get("denied_recalls"):
                                    denial = state_update["denied_recalls"][0]
                                    await websocket.send_json({
                                        "type": "denial_event",
                                        "scope": denial.get("scope") or user_scope,
                                        "reason": denial.get("status", "no_key"),
                                    })
                                elif node_name == "recall_node" and recalled:
                                    await websocket.send_json({
                                        "type": "recall_event",
                                        "count": len(recalled),
                                        "scope": ", ".join(sorted({f.get("scope") or user_scope for f in recalled})),
                                    })
                await producer_task
                after = await asyncio.to_thread(graph.get_state, config)
                for event in _new_events(before.values, after.values):
                    await websocket.send_json({"type": "memory_event", "event": event})
                for approval in _pending_approvals(after):
                    await websocket.send_json({
                        "type": "pending_approval",
                        "status": "pending_approval",
                        "reason": approval["reason"],
                        "fact": approval["candidate_fact"],
                    })
                await websocket.send_json({"type": "done"})
            except Exception as exc:
                logger.exception("Chat stream failed for thread %s", thread_id)
                await websocket.send_json({
                    "type": "error",
                    "message": "The agent could not complete this request.",
                    "detail": str(exc),
                })
    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected for thread: %s", thread_id)
    except Exception as exc:
        logger.error("WebSocket error in chat_stream: %s", exc)
