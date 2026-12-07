import atexit
import os
import shutil
import tempfile

import pytest

# Tests must never touch the developer's real key store, audit ledger, or chat history.
# These are assigned, not defaulted, and must be set before any kryptodb import.
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="kryptodb-tests-")
atexit.register(shutil.rmtree, _TEST_DATA_DIR, ignore_errors=True)
os.environ["KRYPTODB_KEY_DB_PATH"] = os.path.join(_TEST_DATA_DIR, "api_keys.db")
os.environ["KRYPTODB_AUDIT_DB"] = os.path.join(_TEST_DATA_DIR, "audit.db")
os.environ["KRYPTODB_CHECKPOINT_DB"] = os.path.join(_TEST_DATA_DIR, "checkpointer.sqlite")

# Ensure standard test admin key and deterministic test LLM are configured
os.environ.setdefault("KRYPTODB_ADMIN_API_KEY", "test-admin-key")
os.environ.setdefault("LLM_MODEL", "deterministic-engine")

# Wire Cypher query strings into core/ retrieval modules for unit tests
from kryptodb.core.retrieval.hybrid_search import configure_hybrid_search
from kryptodb.core.retrieval.service import configure_retrieval_queries
from kryptodb.core.retrieval.traversal import configure_traversal
from kryptodb.infrastructure.neo4j import queries as _q

configure_hybrid_search(
    client=None,
    queries={
        "HYBRID_VECTOR_ENTITY_QUERY": getattr(_q, "HYBRID_VECTOR_ENTITY_QUERY", ""),
        "HYBRID_FULLTEXT_ENTITY_QUERY": getattr(_q, "HYBRID_FULLTEXT_ENTITY_QUERY", ""),
        "SEMANTIC_SEED_FALLBACK_ENTITY_QUERY": getattr(_q, "SEMANTIC_SEED_FALLBACK_ENTITY_QUERY", ""),
        "SEMANTIC_SEED_FALLBACK_FACT_QUERY": getattr(_q, "SEMANTIC_SEED_FALLBACK_FACT_QUERY", ""),
    },
)
configure_traversal(
    traversal_1hop=getattr(_q, "TRAVERSAL_1HOP_QUERY", ""),
    traversal_2hop=getattr(_q, "TRAVERSAL_2HOP_EXPANSION_QUERY", ""),
)
configure_retrieval_queries(retrospective_query=getattr(_q, "RETROSPECTIVE_FACTS_QUERY", ""))


@pytest.fixture(autouse=True)
def ensure_default_test_api_keys():
    """Ensures test admin key is restored after tests that temporarily modify env."""
    yield
    if "KRYPTODB_ADMIN_API_KEY" not in os.environ:
        os.environ["KRYPTODB_ADMIN_API_KEY"] = "test-admin-key"


@pytest.fixture
def memory_daemon(monkeypatch):
    """Stands in for the daemon behind the agent's HTTP memory tools; records every request.

    Facts live in `.facts` (search-hit edges). Set `.fail_with` to an HTTP status to make writes fail.
    """
    from types import SimpleNamespace

    import httpx

    from kryptodb.agent_runtime.langgraph import graph as agent_graph

    daemon = SimpleNamespace(requests=[], facts=[], fail_with=None)

    def respond(method, url, headers=None, json=None, timeout=None):
        path = httpx.URL(url).path
        daemon.requests.append(SimpleNamespace(method=method, path=path, headers=headers, json=json))
        if path == "/v1/memory/search":
            return httpx.Response(200, json=[{"provenance_path": [edge]} for edge in daemon.facts])
        if daemon.fail_with:
            return httpx.Response(daemon.fail_with, json={"detail": "refused"})
        if path == "/v1/memory/propose":
            return httpx.Response(200, json={**json, "id": f"fact-{len(daemon.requests)}", "status": "active"})
        if method == "DELETE":
            return httpx.Response(200, json={"status": "forgotten", "id": path.rsplit("/", 1)[1]})
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(agent_graph.httpx, "post", lambda url, **kw: respond("POST", url, **kw))
    monkeypatch.setattr(agent_graph.httpx, "delete", lambda url, **kw: respond("DELETE", url, **kw))
    return daemon
