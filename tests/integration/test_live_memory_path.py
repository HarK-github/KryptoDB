"""Retrieval and memory-service behaviour against a real Neo4j (skipped when none is reachable)."""

from __future__ import annotations

import os
import socket
import uuid
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from kryptodb.core.identity.authentication import authenticator
from kryptodb.daemon.app import app


@pytest.fixture(scope="module")
def live():
    # Only a closed port may skip; any later failure is a real one.
    address = urlparse(os.environ.get("NEO4J_URI", "bolt://localhost:7687"))
    try:
        socket.create_connection((address.hostname, address.port or 7687), timeout=2).close()
    except OSError as exc:
        pytest.skip(f"Neo4j is not reachable: {exc}")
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
