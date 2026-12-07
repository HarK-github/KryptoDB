"""Retrieval and memory-service behaviour against a real Neo4j (skipped when none is reachable)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from kryptodb.core.identity.authentication import authenticator
from kryptodb.daemon.app import app


@pytest.fixture(scope="module")
def live(live_neo4j):
    from kryptodb.core.memory.memory_service import memory_service
    from kryptodb.core.retrieval.service import retrieval_service
    from kryptodb.core.retrieval.traversal import multihop_traverser

    saved = [(obj, dict(vars(obj))) for obj in (memory_service, retrieval_service, multihop_traverser)]
    with TestClient(app) as client:
        yield client
    for obj, state in saved:
        vars(obj).clear()
        vars(obj).update(state)


@pytest.fixture
def api(live):
    tenant = f"t-{uuid.uuid4().hex[:10]}"

    class Api:
        tenant_id = tenant

        def key(self, *scopes):
            key = f"kdb-{uuid.uuid4().hex}"
            authenticator.register_agent_key(api_key=key, agent_id="live-agent", tenant_id=tenant, scopes=list(scopes))
            return key

        def call(self, method, path, key, **kwargs):
            headers = {"Authorization": f"Bearer {key}", **kwargs.pop("headers", {})}
            return live.request(method, path, headers=headers, **kwargs)

        def write(self, key, s, p, o, scope="default"):
            res = self.call("POST", "/v1/memory/propose", key,
                            json={"subject": s, "predicate": p, "object": o, "scope": scope})
            assert res.status_code == 200, res.text
            return res.json()

        def search(self, key, query, headers=None, **body):
            res = self.call("POST", "/v1/memory/search", key, json={"query": query, "top_k": 10, **body},
                            headers=headers or {})
            assert res.status_code == 200, res.text
            return {(e["source"], e["predicate"], e["target"], e["status"])
                    for hit in res.json() for e in hit["provenance_path"]}
    return Api()


def test_write_stays_in_the_authorized_scope(api):
    key = api.key("default", "research", "engineering")
    assert {api.write(key, "Alice", "MANAGES", f"P{i}")["scope"] for i in range(5)} == {"default"}


def test_two_hop_recall_and_history(api):
    key = api.key("default")
    api.write(key, "Alice", "MANAGES", "Bob")
    api.write(key, "Bob", "OWNS", "Falcon")
    api.write(key, "Alice", "WORKS_FOR", "Acme")
    api.write(key, "Alice", "WORKS_FOR", "Globex")
    now = api.search(key, "Alice")
    assert ("Bob", "OWNS", "Falcon", "active") in now
    assert ("Alice", "WORKS_FOR", "Globex", "active") in now
    assert not [e for e in now if e[2] == "Acme"]
    past = api.search(key, "Who did Alice work for previously?")
    assert ("Alice", "WORKS_FOR", "Acme", "superseded") in past


def test_search_by_time_and_for_replaced_facts(api):
    key = api.key("default")
    start = datetime.now(timezone.utc)
    api.write(key, "Alice", "LIVES_IN", "Paris")
    api.write(key, "Alice", "LIVES_IN", "Berlin")
    forgotten = api.write(key, "Alice", "OWNS", "Boat")
    api.call("DELETE", f"/v1/memory/{forgotten['id']}", key)
    both = {("Alice", "LIVES_IN", "Paris", "superseded"), ("Alice", "LIVES_IN", "Berlin", "active")}

    assert api.search(key, "Alice", include_superseded=True) == both
    assert api.search(key, "Alice") == {("Alice", "LIVES_IN", "Berlin", "active")}

    # The question names no entity, and the bound is in another timezone than the stored time
    since = start.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    assert api.search(key, "what did I tell you", recorded_since=since) == both
    assert api.search(key, "what did I tell you", recorded_until=since) == set()
    assert api.search(api.key("research"), "what did I tell you", recorded_since=since) == set()
    naive = api.call("POST", "/v1/memory/search", key, json={"query": "x", "recorded_since": "2026-01-01T00:00:00"})
    assert naive.status_code == 422


def test_a_changed_home_replaces_the_old_one(api):
    key = api.key("default")
    api.write(key, "Bob", "LIVES_IN", "Paris")
    api.write(key, "Bob", "LIVES_IN", "Berlin")
    assert api.search(key, "Where does Bob live now?") == {("Bob", "LIVES_IN", "Berlin", "active")}
    assert ("Bob", "LIVES_IN", "Paris", "superseded") in api.search(key, "Where did Bob previously live?")


def test_a_replaced_or_forgotten_fact_can_be_saved_again(api):
    key = api.key("default")
    for home in ("Paris", "Berlin", "Paris"):
        api.write(key, "Bob", "LIVES_IN", home)
    assert api.search(key, "Where does Bob live now?") == {("Bob", "LIVES_IN", "Paris", "active")}
    for _ in range(2):
        fact = api.write(key, "Bob", "LIKES", "tea")
        assert api.call("DELETE", f"/v1/memory/{fact['id']}", key).status_code == 200
    assert api.write(key, "Bob", "LIKES", "tea")["id"] == api.write(key, "Bob", "LIKES", "tea")["id"]


class TopicEmbedder:
    """Stands in for the real model: texts on the same topic are similar, whatever words they use."""

    is_semantic = True
    topics = (("vacation", "on_leave"), ("employer", "works_for"))

    def embed(self, text):
        vector = [0.0] * 384
        vector[next((i for i, words in enumerate(self.topics) if any(w in text.lower() for w in words)), 383)] = 1.0
        return vector


def test_search_by_meaning(api, monkeypatch):
    from kryptodb.core.memory.memory_service import memory_service
    from kryptodb.core.retrieval.hybrid_search import hybrid_search_engine

    for holder in (memory_service.store, hybrid_search_engine):
        monkeypatch.setattr(holder, "embedder", TopicEmbedder())
    key = api.key("default", "research")
    api.write(key, "Priya", "ON_LEAVE", "next week")
    api.write(key, "Priya", "OWNS", "Checkout")
    api.write(key, "Omar", "ON_LEAVE", "in May", scope="research")
    api.write(key, "Alice", "WORKS_FOR", "Acme")
    api.write(key, "Alice", "WORKS_FOR", "Globex")
    for i in range(12):  # newer facts on the same entity must not crowd it out
        api.write(key, "Priya", "USES", f"Tool{i}")

    question = "Who is taking a vacation?"
    priya, omar = ("Priya", "ON_LEAVE", "next week", "active"), ("Omar", "ON_LEAVE", "in May", "active")
    assert api.search(key, question) == {priya, omar}
    assert api.search(api.key("default"), question) == {priya}
    assert api.search(api.key("engineering"), question) == set()
    old, new = ("Alice", "WORKS_FOR", "Acme", "superseded"), ("Alice", "WORKS_FOR", "Globex", "active")
    assert api.search(key, "Name the employer") == {new}
    assert api.search(key, "Name the employer", include_superseded=True) == {old, new}


@pytest.fixture
def names(api, monkeypatch):
    """Scripts the judge; `judge.answer` is a verdict for the best candidate, None if there is no model."""
    from types import SimpleNamespace

    from kryptodb.core.memory.memory_service import memory_service
    from kryptodb.core.memory.name_judge import NameJudgement, Verdict

    state = SimpleNamespace(answer=None, asked=[])

    def judge(name, fact, conversation, candidates):
        state.asked.append((name, [c.name for c in candidates]))
        if state.answer is None:
            return None
        return NameJudgement(Verdict(state.answer), entity=candidates[0].name, possible=[c.name for c in candidates], always=True)

    monkeypatch.setattr(memory_service.entity_resolver, "judge", judge)
    return state


def test_names_for_one_entity_share_it_and_find_it(api, names):
    key = api.key("default")
    api.write(key, "Checkout API", "OWNED_BY", "Alice")
    assert api.write(key, "the Checkout-API", "DEPENDS_ON", "Vault")["subject"] == "Checkout API"
    api.write(key, "Kubernetes", "HOSTED_BY", "Hetzner")
    names.answer = "same"
    saved = api.write(key, "K8s", "MANAGED_BY", "Priya")
    assert (saved["subject"], saved["metadata"]["subject_written"]) == ("Kubernetes", "K8s")
    stored = api.call("GET", f"/v1/memory/{saved['id']}", key).json()
    assert stored["metadata"]["subject_written"] == "K8s"
    assert ("Kubernetes", "HOSTED_BY", "Hetzner", "active") in api.search(key, "Who hosts K8s?")
    assert api.search(api.key("research"), "Who hosts K8s?") == set()


def test_merging_and_separating_people(api, names):
    key = api.key("default")
    api.write(key, "Bob Smith", "LIVES_IN", "Paris")
    names.answer = "unsure"
    saved = api.write(key, "Bob", "LIVES_IN", "Berlin")
    question = saved["metadata"]["name_question"]
    assert (saved["subject"], question["text"]) == ("Bob", "Is Bob the same as Bob Smith?")
    api.write(key, "Dana", "REPORTS_TO", "Bob")

    def answer(same_as):
        res = api.call("POST", "/v1/memory/names", key, json={"name": "Bob", "options": question["options"], "same_as": same_as})
        assert res.status_code == 200, res.text
        return res.json()

    alias = answer("Bob Smith")
    # One person has one home: the later one
    assert api.search(key, "Where does Bob Smith live", include_superseded=True) >= {
        ("Bob Smith", "LIVES_IN", "Berlin", "active"), ("Bob Smith", "LIVES_IN", "Paris", "superseded"),
        ("Dana", "REPORTS_TO", "Bob Smith", "active"), ("Bob Smith", "ALSO_KNOWN_AS", "Bob", "active")}

    assert api.call("DELETE", f"/v1/memory/{alias['fact_id']}", key).status_code == 200
    facts = {(f["subject"], f["predicate"], f["object"]) for f in api.call("GET", "/v1/memory", key).json()}
    assert facts == {("Bob Smith", "LIVES_IN", "Paris"), ("Bob", "LIVES_IN", "Berlin"), ("Dana", "REPORTS_TO", "Bob")}
    # Writing what is now elsewhere must not be mistaken for a repetition
    assert api.write(key, "Bob Smith", "LIVES_IN", "Berlin")["subject"] == "Bob Smith"
    assert ("Bob", "LIVES_IN", "Berlin", "active") in api.search(key, "Where does Bob live")


def test_an_undone_merge_does_not_bring_back_old_values(api, names):
    key = api.key("default")
    api.write(key, "Bob Smith", "LIVES_IN", "Paris")
    names.answer = "same"
    api.write(key, "Bob", "LIVES_IN", "Berlin")
    api.write(key, "Bob Smith", "LIVES_IN", "Rome")
    res = api.call("POST", "/v1/memory/names", key, json={"name": "Bob", "options": ["Bob Smith"]})
    assert res.json()["facts_separated"] == 1
    facts = {(f["subject"], f["object"]) for f in api.call("GET", "/v1/memory", key).json()}
    assert facts == {("Bob Smith", "Rome"), ("Bob", "Berlin")}


def test_names_never_cross_scopes(api, names):
    both = api.key("default", "research")
    api.write(both, "Bob Smith", "OWNS", "SecretLab", scope="research")
    names.answer = "same"
    assert api.write(both, "Bob", "LIKES", "tea")["subject"] == "Bob"
    assert names.asked == []
    api.write(both, "Bob", "LIKES", "chess", scope="research")
    assert api.search(api.key("default"), "Bob") == {("Bob", "LIKES", "tea", "active")}
    denied = api.call("POST", "/v1/memory/names", api.key("default"),
                      json={"name": "Bob", "options": ["Bob Smith"], "same_as": "Bob Smith", "scope": "research"})
    assert denied.status_code == 403


def test_new_names_written_at_once(api):
    from concurrent.futures import ThreadPoolExecutor

    from kryptodb.core.memory.memory_service import memory_service

    key = api.key("default")
    spellings = ["Order Service", "the Order Service", "Order-Service", "order service"] * 4
    with ThreadPoolExecutor(8) as pool:
        saved = list(pool.map(lambda i: api.write(key, spellings[i], "DEPENDS_ON", f"Part{i}"), range(16)))
        # As separate processes would, without the lock of this one
        names = memory_service.entity_resolver.names
        now = datetime.now(timezone.utc)
        claimed = list(pool.map(lambda n: names.claim(n, "pay flow", api.tenant_id, "default", now), ["Pay Flow", "Pay-Flow"] * 8))
    assert len({f["subject"] for f in saved}) == 1 and len(set(claimed)) == 1


def test_several_values_and_replacing_one(api):
    key = api.key("default")
    python = api.write(key, "User", "USES", "Python")
    api.write(key, "User", "USES", "Docker")
    assert {e[2] for e in api.search(key, "What does the User use")} == {"Python", "Docker"}
    res = api.call("POST", "/v1/memory/propose", key,
                   json={"subject": "User", "predicate": "USES", "object": "Go", "replaces": python["id"]})
    assert res.status_code == 200
    assert {e[2] for e in api.search(key, "What does the User use")} == {"Docker", "Go"}
    assert ("User", "USES", "Python", "superseded") in api.search(key, "What did the User use previously?")


def test_sensitive_facts(api):
    key = api.key("default")
    health = {"subject": "Bob", "predicate": "DIAGNOSED_WITH", "object": "flu"}
    assert api.call("POST", "/v1/memory/propose", key, json=health).status_code == 409
    assert api.call("POST", "/v1/memory/propose", key, json={**health, "approved": True}).status_code == 200
    secret = {"subject": "User", "predicate": "HAS_PASSWORD", "object": "swordfish", "approved": True}
    refused = api.call("POST", "/v1/memory/propose", key, json=secret)
    assert refused.status_code == 400 and "swordfish" not in refused.text
    for path in ("/memory", "/api/v1/memory/write"):
        assert api.call("POST", path, key, json={**secret, "scope": "default"}).status_code == 400


def test_search_never_crosses_scopes_or_tenants(api):
    both = api.key("default", "research")
    api.write(both, "Alice", "USES", "Redis", scope="research")
    assert api.search(api.key("default"), "Alice") == set()
    assert api.search(both, "Alice")
    admin = os.environ["KRYPTODB_ADMIN_API_KEY"]
    assert api.search(admin, "Alice", headers={"X-Tenant-ID": api.tenant_id})
    assert api.search(admin, "Alice", headers={"X-Tenant-ID": f"{api.tenant_id}-other"}) == set()


def test_list_and_forget(api):
    key = api.key("default")
    fact = api.write(key, "Alice", "MANAGES", "Bob")
    listed = api.call("GET", "/v1/memory", key).json()
    assert fact["id"] in str(listed)
    assert api.call("DELETE", f"/v1/memory/{fact['id']}", api.key("research")).status_code == 404
    assert api.call("DELETE", f"/v1/memory/{fact['id']}", key).status_code == 200
    assert api.call("DELETE", f"/v1/memory/{fact['id']}", key).status_code == 404
    assert api.search(key, "Alice") == set()


def test_snapshot_shows_only_visible_facts_and_their_entities(api):
    both = api.key("default", "research")
    shown = api.write(both, "Alice", "MANAGES", "Bob")
    api.write(both, "Mallory", "OWNS", "SecretLab", scope="research")

    def snapshot(key, **params):
        data = api.call("GET", "/graph/snapshot", key, params=params).json()
        return {n["name"] for n in data["nodes"] if n["tenant_id"] == api.tenant_id}, {e["id"] for e in data["edges"]}

    names, edges = snapshot(api.key("default"))
    assert names == {"Alice", "Bob"} and edges == {shown["id"]}
    admin = os.environ["KRYPTODB_ADMIN_API_KEY"]
    names, edges = snapshot(admin)
    assert names == {"Alice", "Bob", "Mallory", "SecretLab"} and shown["id"] in edges

    api.call("DELETE", f"/api/v1/memory/revoke/{shown['id']}", both)
    assert snapshot(api.key("default")) == (set(), set())
