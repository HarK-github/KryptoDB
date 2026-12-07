"""The "*" scope grants every scope in the key's own tenant, and nothing else."""

import uuid

import pytest
from fastapi.testclient import TestClient

from kryptodb.core.context import RequestContext
from kryptodb.core.filters import FilterBuilder
from kryptodb.core.identity.authentication import authenticator
from kryptodb.daemon.app import app

client = TestClient(app)


def headers(role):
    key = f"kdb-{uuid.uuid4().hex}"
    authenticator.register_agent_key(api_key=key, agent_id="wild", tenant_id="acme", scopes=["*"], role=role)
    return {"Authorization": f"Bearer {key}"}


def test_wildcard_writer_cannot_administer_or_cross_tenants():
    auth = headers("writer")
    assert client.post("/admin/api-keys", headers=auth, json={"agent_id": "x", "role": "admin"}).status_code == 403
    for tenant in ("globex", "system"):
        assert client.get("/graph/snapshot", headers=auth, params={"tenant_id": tenant}).status_code == 403


def test_wildcard_reader_cannot_write():
    body = {"subject": "A", "predicate": "USES", "object": "B"}
    assert client.post("/v1/memory/propose", headers=headers("reader"), json=body).status_code == 403


def test_all_tenant_filter_is_admin_only():
    wildcard = RequestContext.create(tenant_id="acme", agent_id="wild", active_scopes=["*"], is_system=True, role="writer")
    with pytest.raises(PermissionError):
        FilterBuilder.build(wildcard, all_tenants=True)
