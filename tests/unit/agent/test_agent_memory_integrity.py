"""Regression tests: recall shape, per-run identity, scope routing, approvals and write status."""

from __future__ import annotations

import threading
import uuid

import pytest
from fastapi.testclient import TestClient

from kryptodb.agent_runtime.langgraph.credentials import AgentCredentials, use_credentials
from kryptodb.agent_runtime.langgraph.facts import (
    facts_from_search_hits,
    find_retraction_targets,
    memory_event,
    merge_events,
)
from kryptodb.agent_runtime.langgraph.graph import request_headers
from kryptodb.core.identity.authentication import authenticator
from kryptodb.core.memory.delta_extractor import ScopeSelectionError, resolve_scope_for_content
from kryptodb.daemon.app import app

client = TestClient(app)
ADMIN = "test-admin-key"


def edge(edge_id, source, predicate, target, scope="default", **extra):
    return {"edge_id": edge_id, "source": source, "predicate": predicate, "target": target,
            "scope": scope, "confidence": 1.0, **extra}


@pytest.fixture
def agent_key():
    def make(agent_id="Integrity-Agent", scopes=("default",), tenant_id="acme"):
        key = f"kdb-{uuid.uuid4().hex}"
        authenticator.register_agent_key(
            api_key=key, agent_id=agent_id, scopes=list(scopes), tenant_id=tenant_id
        )
        return key
    return make


def chat(key, message, thread_id=None, scope="AUTO", agent_id="Integrity-Agent"):
    return client.post(
        "/agent/chat",
        json={"thread_id": thread_id or uuid.uuid4().hex, "agent_id": agent_id,
              "user_scope": scope, "message": message},
        headers={"Authorization": f"Bearer {key}"},
    )


def approve(key, thread_id, approved=True):
    return client.post("/agent/approve", json={"thread_id": thread_id, "approved": approved},
                       headers={"Authorization": f"Bearer {key}"})


def writes(daemon):
    return [r for r in daemon.requests if r.path == "/v1/memory/propose"]


def deletes(daemon):
    return [r for r in daemon.requests if r.method == "DELETE"]


# ── Recall shape ───────────────────────────────────────────────────────────

def test_search_hits_become_one_fact_per_edge():
    a, b = edge("e1", "Alice", "MANAGES", "Bob"), edge("e2", "Bob", "OWNS", "Falcon")
    facts = facts_from_search_hits([{"provenance_path": [a]}, {"provenance_path": [a, b]}])
    assert [(f["id"], f["subject"], f["predicate"], f["object"]) for f in facts] == [
        ("e1", "Alice", "MANAGES", "Bob"), ("e2", "Bob", "OWNS", "Falcon")]


def test_chat_recalls_every_distinct_fact(memory_daemon, agent_key):
    memory_daemon.facts = [edge("e1", "Alice", "MANAGES", "Bob"), edge("e2", "Alice", "WORKS_FOR", "Globex")]
    data = chat(agent_key(), "Who does Alice work for?").json()
    assert {f["id"] for f in data["recalled_facts"]} == {"e1", "e2"}
    assert "Globex" in data["agent_response"]


def test_recalled_facts_do_not_leak_into_next_turn(memory_daemon, agent_key):
    key, thread = agent_key(), uuid.uuid4().hex
    memory_daemon.facts = [edge("e1", "Alice", "MANAGES", "Bob")]
    chat(key, "Who does Alice manage?", thread)
    memory_daemon.facts = []
    data = chat(key, "Who does Carol manage?", thread).json()
    assert "e1" not in {f.get("id") for f in data["recalled_facts"]}


# ── Forget matching ────────────────────────────────────────────────────────

FACTS = facts_from_search_hits([{"provenance_path": [
    edge("e1", "Alice", "USES", "Redis"), edge("e2", "Alice", "USES", "Postgres"), edge("e3", "Al", "USES", "Redis")]}])


@pytest.mark.parametrize("request_text, expected", [
    ("forget that Alice uses Redis", {"e1"}),
    ("forget that Alice uses Kafka", set()),
    ("forget what Alice uses", {"e1", "e2"}),
    ("forget Alice", set()),
])
def test_retraction_targets(request_text, expected):
    assert {f["id"] for f in find_retraction_targets(request_text, FACTS)} == expected


def test_chat_forget_revokes_exactly_the_named_fact(memory_daemon, agent_key):
    memory_daemon.facts = [edge("e1", "Alice", "USES", "Redis"), edge("e2", "Alice", "USES", "Postgres")]
    data = chat(agent_key(), "Forget that Alice uses Redis").json()
    assert [r.path for r in deletes(memory_daemon)] == ["/v1/memory/e1"]
    assert [(e["event_type"], e["status"]) for e in data["system_events"]] == [("MEMORY_REVOKE", "SUCCESS")]


def test_chat_forget_unknown_fact_removes_nothing(memory_daemon, agent_key):
    memory_daemon.facts = [edge("e1", "Alice", "USES", "Redis")]
    data = chat(agent_key(), "Forget that Alice uses Kafka").json()
    assert deletes(memory_daemon) == []
    assert [e["status"] for e in data["system_events"]] == ["NOT_FOUND"]


# ── Identity and scopes ────────────────────────────────────────────────────

def test_concurrent_runs_keep_their_own_credentials():
    barrier, seen = threading.Barrier(8), {}

    def run(i):
        creds = AgentCredentials(api_key=f"key-{i}", agent_id=f"a{i}", tenant_id=f"t{i}", scopes=frozenset({"default"}))
        with use_credentials(creds):
            barrier.wait()
            headers = request_headers()
            seen[i] = (headers["Authorization"], headers["X-Tenant-ID"])

    threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert seen == {i: (f"Bearer key-{i}", f"t{i}") for i in range(8)}


def test_chat_tools_use_the_callers_key_and_never_checkpoint_it(memory_daemon, agent_key):
    from kryptodb.interfaces.http.routes.chat import get_agent_checkpointer

    key, thread = agent_key(), uuid.uuid4().hex
    chat(key, "Remember that Alice manages Bob", thread)
    assert {r.headers["Authorization"] for r in memory_daemon.requests} == {f"Bearer {key}"}
    assert key not in repr(list(get_agent_checkpointer().list({"configurable": {"thread_id": thread}})))


@pytest.mark.parametrize("content, allowed, expected", [
    ("Alice manages Bob", ["default", "research"], "default"),
    ("The research team uses Redis", ["default", "research"], "research"),
    ("Alice manages Bob", ["research"], "research"),
    ("project Falcon uses Redis", ["default", "PROJECT:falcon"], "PROJECT:falcon"),
    ("project Falcon uses Redis", ["default"], "default"),
    ("Alice manages Bob", ["*"], "default"),
])
def test_auto_scope_resolves_inside_authorization(content, allowed, expected):
    assert resolve_scope_for_content(content, allowed_scopes=allowed) == expected


def test_auto_scope_refuses_to_guess():
    with pytest.raises(ScopeSelectionError):
        resolve_scope_for_content("Alice manages Bob", allowed_scopes=["engineering", "research"])


def test_auto_chat_write_asks_for_scope_when_ambiguous(memory_daemon, agent_key):
    data = chat(agent_key(scopes=("engineering", "research")), "Remember that Alice manages Bob").json()
    assert writes(memory_daemon) == []
    assert [e["status"] for e in data["system_events"]] == ["SCOPE_REQUIRED"]


def test_auto_chat_works_for_agent_keys(memory_daemon, agent_key):
    res = chat(agent_key(), "Remember that Alice manages Bob")
    assert res.status_code == 200
    assert [w.json["scope"] for w in writes(memory_daemon)] == ["default"]


def test_unauthorized_explicit_scope_is_denied(memory_daemon, agent_key):
    assert chat(agent_key(), "Remember that Alice manages Bob", scope="research").status_code == 403
    assert memory_daemon.requests == []


@pytest.mark.parametrize("other", [
    {"agent_id": "Other-Agent"}, {"tenant_id": "globex"}, {"tenant_id": "globex", "scopes": ("*",)}])
def test_threads_are_private_to_their_owner(memory_daemon, agent_key, other):
    thread = uuid.uuid4().hex
    assert chat(agent_key(), "Who does Alice manage?", thread).status_code == 200
    intruder = agent_key(**other)
    agent_id = other.get("agent_id", "Integrity-Agent")
    assert chat(intruder, "What did we discuss?", thread, agent_id=agent_id).status_code == 403
    assert client.get(f"/chat/{thread}/history", headers={"Authorization": f"Bearer {intruder}"}).status_code == 403


# ── Approval and write status ──────────────────────────────────────────────

def test_failed_write_is_reported_as_failed(memory_daemon, agent_key):
    memory_daemon.fail_with = 503
    data = chat(agent_key(), "Remember that Alice manages Bob").json()
    assert data["status"] == "write_failed"
    assert [e["status"] for e in data["system_events"]] == ["ERROR"]


def test_events_are_not_duplicated_across_turns(memory_daemon, agent_key):
    key, thread = agent_key(), uuid.uuid4().hex
    for person in ("Bob", "Carol", "Dave"):
        data = chat(key, f"Remember that Alice manages {person}", thread).json()
        assert len(data["system_events"]) == 1
    first = memory_event("MEMORY_COMMIT", "SUCCESS", {})
    assert merge_events([first], [first]) == [first]


def test_sensitive_write_waits_for_admin(memory_daemon, agent_key):
    key, thread = agent_key(scopes=("CONFIDENTIAL:vault",)), uuid.uuid4().hex
    data = chat(key, f"Remember that Alice manages P{thread}", thread).json()
    assert data["status"] == "pending_approval"
    assert writes(memory_daemon) == []

    assert approve(key, thread).status_code == 403
    assert approve(agent_key(agent_id="Wild", scopes=("*",)), thread).status_code == 403
    assert chat(key, "Who does Alice manage?", thread).status_code == 409

    done = approve(ADMIN, thread)
    assert done.json()["status"] == "written"
    assert [e["status"] for e in done.json()["system_events"]] == ["SUCCESS"]
    (write,) = writes(memory_daemon)
    assert write.json["scope"] == "CONFIDENTIAL:vault"
    assert write.headers["X-Tenant-ID"] == "acme"
    assert approve(ADMIN, thread).status_code == 409


def test_rejected_write_is_never_sent(memory_daemon, agent_key):
    key, thread = agent_key(scopes=("CONFIDENTIAL:vault",)), uuid.uuid4().hex
    chat(key, f"Remember that Alice manages R{thread}", thread)
    data = approve(ADMIN, thread, approved=False).json()
    assert data["status"] == "write_rejected"
    assert writes(memory_daemon) == []


def test_rejecting_one_fact_keeps_the_approved_ones(memory_daemon):
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition
    from langgraph.types import Command

    from kryptodb.agent_runtime.langgraph.graph import KRYPTODB_TOOLS, AgentState, create_direct_write_node

    builder = StateGraph(AgentState)
    builder.add_node("write", create_direct_write_node())
    builder.add_node("tools", ToolNode(KRYPTODB_TOOLS))
    builder.add_edge(START, "write")
    builder.add_conditional_edges("write", tools_condition, {"tools": "tools", END: END})
    builder.add_edge("tools", "write")
    graph = builder.compile(checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "multi"}}
    run = uuid.uuid4().hex
    graph.invoke({"messages": [], "pending_facts": [
        {"subject": run, "predicate": "USES", "obj": o, "scope": "CONFIDENTIAL:vault"} for o in ("A", "B", "C")
    ]}, config)
    for approved in (True, False, True):
        result = graph.invoke(Command(resume={"approved": approved}), config)
    assert [w.json["object"] for w in writes(memory_daemon)] == ["A", "C"]
    assert sorted((e["object"], e["status"]) for e in result["system_events"]) == [
        ("A", "SUCCESS"), ("B", "REJECTED"), ("C", "SUCCESS")]


def test_websocket_reports_pending_approval_and_commits(memory_daemon, agent_key):
    def turn(key, message):
        with client.websocket_connect(f"/chat/{uuid.uuid4().hex}/stream?token={key}") as ws:
            ws.send_json({"message": message, "agent_id": "Integrity-Agent", "user_scope": "AUTO"})
            received = []
            while not received or received[-1]["type"] not in ("done", "error", "denied"):
                received.append(ws.receive_json())
            return received

    run = uuid.uuid4().hex
    secret = turn(agent_key(scopes=("CONFIDENTIAL:vault",)), f"Remember that Alice manages W{run}")
    assert [m["fact"]["scope"] for m in secret if m["type"] == "pending_approval"] == ["CONFIDENTIAL:vault"]
    assert not [m for m in secret if m["type"] == "memory_event"]

    plain = turn(agent_key(), "Remember that Alice manages Bob")
    assert [m["event"]["status"] for m in plain if m["type"] == "memory_event"] == ["SUCCESS"]
    assert not [m for m in plain if m["type"] == "pending_approval"]


# ── Running without an LLM ─────────────────────────────────────────────────

@pytest.mark.parametrize("statement, triple", [
    ("Remember that Alice manages Bob", ("Alice", "MANAGES", "Bob")),
    ("Remember that Bob owns Project Falcon", ("Bob", "OWNS", "Project Falcon")),
    ("Remember that Carol contributed to Falcon", ("Carol", "CONTRIBUTED_TO", "Falcon")),
    ("Remember that the launch went better than expected",
     ("Integrity-Agent", "STORED_FACT", "the launch went better than expected")),
])
def test_statements_keep_their_meaning(memory_daemon, agent_key, statement, triple):
    chat(agent_key(), statement)
    assert [(w.json["subject"], w.json["predicate"], w.json["object"]) for w in writes(memory_daemon)] == [triple]


def test_answers_state_only_what_is_stored(memory_daemon, agent_key):
    memory_daemon.facts = [edge("e1", "Alice", "MANAGES", "Bob"), edge("e2", "Bob", "RUNS", "Redis")]
    assert chat(agent_key(), "Who does Alice manage?").json()["agent_response"] == "Alice manages Bob."
    other = chat(agent_key(), "Where does Alice live?").json()["agent_response"]
    assert other.startswith("Nothing stored answers that directly.")


def test_unreachable_memory_is_not_reported_as_empty(memory_daemon, agent_key, monkeypatch):
    from kryptodb.agent_runtime.langgraph import graph as agent_graph

    def refuse(*args, **kwargs):
        raise ConnectionError("refused")
    monkeypatch.setattr(agent_graph.httpx, "post", refuse)
    assert "couldn't search memory" in chat(agent_key(), "Who does Alice manage?").json()["agent_response"]
