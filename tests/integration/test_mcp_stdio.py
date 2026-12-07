"""Runs the MCP server the way clients do: as a stdio subprocess, with no daemon."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

from kryptodb.core.identity.authentication import authenticator

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def mcp_session():
    address = urlparse(os.environ.get("NEO4J_URI", "bolt://localhost:7687"))
    try:
        socket.create_connection((address.hostname, address.port or 7687), timeout=2).close()
    except OSError as exc:
        pytest.skip(f"Neo4j is not reachable: {exc}")
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    def run(scopes, scenario):
        key = f"kdb-{uuid.uuid4().hex}"
        authenticator.register_agent_key(
            api_key=key, agent_id="mcp-live", tenant_id=f"t-{uuid.uuid4().hex[:10]}", scopes=scopes)
        transport = StdioTransport(
            command=sys.executable, args=["-m", "kryptodb.interfaces.mcp.server"],
            env={**os.environ, "KRYPTODB_API_KEY": key}, cwd=str(REPO))

        async def main():
            async with Client(transport) as client:
                async def call(tool, **args):
                    text = (await client.call_tool(tool, args)).content[0].text
                    return json.loads(text) if text[:1] in "[{" else text
                await scenario(call)
        asyncio.run(asyncio.wait_for(main(), timeout=60))
    return run


def test_memory_lifecycle_over_stdio(mcp_session):
    async def scenario(call):
        first = await call("propose_memory", subject="Alice", predicate="MANAGES", obj="Bob")
        assert (first["status"], first["scope"]) == ("active", "default")
        await call("propose_memory", subject="Bob", predicate="OWNS", obj="Falcon")
        hits = await call("query_memory", query="Alice")
        assert any("Falcon" in h["provenance_chain"] and h["hops"] == 2 for h in hits)
        assert first["fact_id"] in {i for h in hits for i in h["fact_ids"]}
        assert len(await call("list_memories")) == 2
        fixed = await call("correct_memory", id=first["fact_id"], new_value="Carol")
        assert fixed["status"] == "corrected"
        assert (await call("forget_memory", id=fixed["new_id"]))["status"] == "revoked"
        assert (await call("forget_memory", id=fixed["new_id"]))["status"] == "not_found"
        assert [m["subject"] for m in await call("list_memories")] == ["Bob"]
        assert (await call("record_event", session_id="s1", role="user", content="hi"))["status"] == "recorded"
    mcp_session(["default"], scenario)


def test_session_limits_over_stdio(mcp_session):
    async def scenario(call):
        assert (await call("session_show"))["active_scopes"] == ["default", "research"]
        stored = await call("propose_memory", subject="Alice", predicate="USES", obj="Redis", scope="research")
        assert stored["scope"] == "research"
        assert (await call("session_activate", scopes=["default"]))["active_scopes"] == ["default"]
        assert await call("list_memories") == []
        assert (await call("query_memory", query="Alice", requested_scope="research"))["status"] == "denied"
        assert (await call("session_activate", scopes=["secret"]))["status"] == "denied"
        assert (await call("session_activate", scopes=["research"]))["active_scopes"] == ["default", "research"]
        assert len(await call("list_memories")) == 1
    mcp_session(["default", "research"], scenario)
