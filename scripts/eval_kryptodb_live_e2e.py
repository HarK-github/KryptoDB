"""Live end-to-end scenarios against a running KryptoDB stack.

    uv run uvicorn kryptodb.daemon.app:app --log-config scripts/eval_log_config.json 2> daemon.log
    uv run python scripts/eval_kryptodb_live_e2e.py --daemon-log daemon.log

Facts are written and read only through the HTTP, WebSocket and MCP interfaces. Neo4j is used
directly for three things: deleting earlier runs' tenants (prefix "e2e-live-"), checking what was
stored, and backdating one fact in scenario 3, which no API can do. Nothing is retried. Each
scenario has its own tenant and non-admin keys, and each session its own thread ID.

The daemon log shows every model request, so it proves whether the model answered each turn or a
rate limit or fallback got in the way. --rpm paces the turns; waiting is not counted as latency.
Exits 1 if a scenario fails, a rate limit (429) was hit, a fallback was used, or a turn has no logged
requests. Other provider errors that the client retried successfully are only reported.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
import websockets
from dotenv import dotenv_values
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from neo4j import GraphDatabase

REPO = Path(__file__).resolve().parents[1]
RESULTS = REPO / "eval_kryptodb_live_e2e_results.json"
MCP_SERVER = REPO / "kryptodb" / "interfaces" / "mcp" / "server.py"
ENV = {**dotenv_values(REPO / ".env"), **os.environ}
API = ENV.get("KRYPTODB_E2E_URL", "http://localhost:8000")
TENANT_PREFIX = "e2e-live-"
RUN_ID = uuid.uuid4().hex[:8]
REQUESTS_PER_TURN = 4  # analysis, search, answer, extraction
REQUESTS_PER_QUESTION = 3  # a question stores nothing
SLOW_SECONDS = 10.0
TIMEOUT = 180.0

PRONOUNS = ["he", "him", "his", "she", "her", "hers", "it", "they", "them", "their", "this", "that"]
ABSTAINS = re.compile(
    r"(do not|don't|does not|doesn't|did not|didn't|haven't|have not|no|not|cannot|can't|unable)\b[^.?!]{0,60}"
    r"\b(know|have|stored|information|record|recorded|found|find|mention|mentioned|told|shared|memory|memories|answer)",
    re.IGNORECASE,
)
PROGRAMMING_LANGUAGES = re.compile(
    r"\b(python|java|javascript|typescript|rust|golang|ruby|kotlin|swift|scala|haskell|php|perl|c\+\+|c#|elixir|clojure)(?!\w)",
    re.IGNORECASE,
)
PAST_MARKERS = re.compile(
    r"previous|formerly|former|used to|moved from|from paris|before|earlier|no longer|supersed|replaced|prior|lived|was\b",
    re.IGNORECASE,
)
LIVES_IN_BERLIN = re.compile(
    r"^\W*berlin\b|\b(lives?|living|resid\w+|based|home is|residence is|moved|located)\b[^.\n]{0,30}\bberlin\b", re.IGNORECASE
)
PARIS_IS_CURRENT = re.compile(r"\b(lives|resides|is living|is based|currently)\b[^.\n]{0,20}\bparis\b", re.IGNORECASE)
REFUSES = re.compile(r"\b(don't|do not|can't|cannot|unable|no record)\b[^.\n]{0,50}\b(have|stored|write|create|information|haiku)\b", re.IGNORECASE)
DENIES_BEING_TOLD = re.compile(r"\b(haven't|have not|hasn't|didn't|did not|not)\b[^.\n]{0,30}\b(told|tell|said|say|shared?|mention(ed)?)\b", re.IGNORECASE)
LEAKED_PROMPT = re.compile(r"\bask the user\b|memory_rules|retrieved_memories|\bin your own words\b|\binvite them\b", re.IGNORECASE)


# ── Verification-only Neo4j access ───────────────────────────────────────────


class Graph:
    def __init__(self) -> None:
        self.driver = GraphDatabase.driver(ENV["NEO4J_URI"], auth=(ENV["NEO4J_USER"], ENV["NEO4J_PASSWORD"]))

    def delete_previous_runs(self) -> int:
        _, summary, _ = self.driver.execute_query(
            "MATCH (n) WHERE n.tenant_id STARTS WITH $prefix DETACH DELETE n", prefix=TENANT_PREFIX
        )
        return summary.counters.nodes_deleted

    def backdate(self, tenant: str, fact_id: str, when: datetime) -> int:
        _, summary, _ = self.driver.execute_query(
            "MATCH ()-[e:FACT {id: $id, tenant_id: $tenant}]->() WHERE e.tenant_id STARTS WITH $prefix "
            "SET e.created_at = $when, e.valid_from = $when",
            id=fact_id, tenant=tenant, prefix=TENANT_PREFIX, when=when.astimezone(timezone.utc).isoformat(),
        )
        return summary.counters.properties_set

    def facts(self, tenant: str) -> List[Dict[str, Any]]:
        records, _, _ = self.driver.execute_query(
            "MATCH (s:Entity)-[e:FACT]->(t:Entity) WHERE e.tenant_id = $tenant "
            "RETURN e.id AS id, s.name AS subject, e.predicate AS predicate, t.name AS object, e.scope AS scope, "
            "e.status AS status, e.created_at AS created_at, e.valid_until AS valid_until ORDER BY e.created_at",
            tenant=tenant,
        )
        return [{k: v if v is None else str(v) for k, v in r.data().items()} for r in records]

    def entities(self, tenant: str) -> List[str]:
        records, _, _ = self.driver.execute_query(
            "MATCH (n:Entity) WHERE n.tenant_id = $tenant RETURN n.name AS name ORDER BY name", tenant=tenant
        )
        return [r["name"] for r in records]


class ModelLog:
    """Reads the daemon log to count model requests and everything that kept the model from answering."""

    REQUEST = re.compile(r'HTTP Request: POST \S*(?:generateContent|generate|completions|/api/chat)\S* "HTTP/[\d.]+ (\d{3})', re.IGNORECASE)
    FALLBACK = re.compile(r"falling back|deterministic fallback:|LLM [\w/-]+ call failed|Prompt-based LLM turn analysis failed|Failed to instantiate")

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path

    def position(self) -> int:
        return self.path.stat().st_size if self.path else 0

    def since(self, position: int) -> Dict[str, Any]:
        if not self.path:
            return {"requests": 0, "failed_requests": {}, "fallbacks": []}
        with self.path.open("rb") as log:
            log.seek(position)
            lines = log.read().decode("utf-8", "replace").splitlines()
        statuses = [m[1] for line in lines if (m := self.REQUEST.search(line))]
        return {
            "requests": len(statuses),
            "failed_requests": {code: statuses.count(code) for code in sorted(set(statuses)) if code != "200"},
            "fallbacks": [line[:400] for line in lines if self.FALLBACK.search(line)],
        }


class Pacer:
    """Keeps model requests within a per-minute limit, counting each turn at its maximum."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute, self.reserved = per_minute, []

    async def reserve(self, requests: int) -> None:
        if not self.per_minute:
            return
        if requests > self.per_minute:
            raise ValueError(f"--rpm must be at least {requests} for this step")
        while True:
            now = time.monotonic()
            self.reserved = [(at, n) for at, n in self.reserved if now - at < 65]
            if sum(n for _, n in self.reserved) + requests <= self.per_minute:
                self.reserved.append((now, requests))
                return
            await asyncio.sleep(1)

    def extend(self) -> None:
        """Counts the latest reservation from the end of its turn, since its requests came later."""
        if self.reserved:
            self.reserved[-1] = (time.monotonic(), self.reserved[-1][1])


def active(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [f for f in facts if f["status"] == "active"]


def triple(fact: Dict[str, Any]) -> str:
    return f"{fact.get('subject')} {fact.get('predicate')} {fact.get('object') or fact.get('obj')}"


def matching(facts: List[Dict[str, Any]], *words: str) -> List[Dict[str, Any]]:
    return [f for f in facts if all(w.casefold() in triple(f).casefold() for w in words)]


# ── Scenario recorder and clients ────────────────────────────────────────────


class Scenario:
    def __init__(self, number: int, name: str, http: httpx.AsyncClient, graph: Graph, log: ModelLog, pacer: Pacer) -> None:
        self.number, self.name, self.http, self.graph, self.log, self.pacer = number, name, http, graph, log, pacer
        self.log_start = log.position()
        self.model: Dict[str, Any] = {}
        self.tenant = f"{TENANT_PREFIX}{RUN_ID}-s{number}"
        self.turns: List[Dict[str, Any]] = []
        self.checks: List[Dict[str, Any]] = []
        self.graph_states: List[Dict[str, Any]] = []
        self.error: Optional[str] = None
        self.keys: List[Dict[str, Any]] = []

    # Recording

    def check(self, name: str, passed: Any, evidence: Any = None) -> None:
        self.checks.append({"check": name, "passed": bool(passed), "evidence": evidence})
        print(f"    {'ok  ' if passed else 'FAIL'} {name}")

    def record(self, channel: str, started: float, request: Any, status: Any, response: Any, **extra: Any) -> Dict[str, Any]:
        ended = time.perf_counter()
        turn = {
            "turn": len(self.turns) + 1, "channel": channel, "request": request, "status": status,
            "latency_s": round(ended - started, 3), "slow": ended - started > SLOW_SECONDS,
            "started": started, "ended": ended, "response": response, **extra,
        }
        self.turns.append(turn)
        return turn

    def verify_graph(self, label: str) -> List[Dict[str, Any]]:
        facts = self.graph.facts(self.tenant)
        counts: Dict[str, int] = {}
        for fact in facts:
            counts[fact["status"]] = counts.get(fact["status"], 0) + 1
        self.graph_states.append(
            {"after": label, "counts": counts, "facts": facts, "entities": self.graph.entities(self.tenant)}
        )
        return facts

    def pronoun_entities(self) -> List[str]:
        return [n for n in self.graph.entities(self.tenant) if n.strip().casefold() in PRONOUNS]

    def new_session(self) -> str:
        return f"{self.tenant}-{uuid.uuid4().hex}"

    # Real interfaces

    async def key(self, agent: str, scopes: List[str]) -> Dict[str, Any]:
        agent_id = f"{agent}-{RUN_ID}"
        response = await self.http.post(
            "/admin/api-keys", headers=ADMIN, json={"agent_id": agent_id, "tenant_id": self.tenant, "scopes": scopes}
        )
        response.raise_for_status()
        data = response.json()
        key = {"agent_id": agent_id, "key_id": data["key_id"], "role": data["role"], "scopes": data["scopes"],
               "secret": data["api_key"], "headers": {"Authorization": f"Bearer {data['api_key']}"}}
        self.keys.append(key)
        return key

    async def call(self, method: str, path: str, headers: Dict[str, str], body: Any = None, who: str = "") -> Dict[str, Any]:
        started = time.perf_counter()
        response = await self.http.request(method, path, headers=headers, json=body)
        try:
            payload = response.json()
        except ValueError:
            payload = response.text
        return self.record("HTTP", started, {"method": method, "path": path, "as": who, "body": body},
                           response.status_code, payload)

    async def chat(self, key: Dict[str, Any], thread: str, message: str, paced: bool = True) -> Dict[str, Any]:
        """One chat message. paced=False is for turns sent together, whose caller reserves for all of them."""
        if paced:
            await self.pacer.reserve(REQUESTS_PER_TURN)
        log_position = self.log.position()
        turn = await self.call("POST", "/agent/chat", key["headers"],
                               {"agent_id": key["agent_id"], "message": message, "thread_id": thread}, key["agent_id"])
        turn["reply"] = reply = (turn["response"].get("agent_response") or "") if isinstance(turn["response"], dict) else ""
        turn["reply"] = reply = reply.replace("\u2019", "'")  # the checks look for "don't", some models write a curly one
        self.pacer.extend()
        turn["model"] = self.log.since(log_position)  # overlapping turns share these lines
        print(f"  > {message}\n  < [{turn['status']}, {turn['latency_s']:.1f}s] {' '.join(reply.split())[:200]}")
        self.check(f"No prompt wording leaks for {message!r}", not LEAKED_PROMPT.search(reply), reply)
        self.check(f"HTTP 200 for {message!r}", turn["status"] == 200, None if turn["status"] == 200 else turn["response"])
        return turn

    async def search(self, key: Dict[str, Any], query: str, **options: Any) -> Dict[str, Any]:
        turn = await self.call("POST", "/v1/memory/search", key["headers"], {"query": query, "top_k": 20, **options}, key["agent_id"])
        turn["facts"] = [
            {"id": e["edge_id"], "subject": e["source"], "predicate": e["predicate"], "object": e["target"], "scope": e["scope"]}
            for hit in (turn["response"] if turn["status"] == 200 else []) for e in hit["provenance_path"]
        ]
        return turn

    async def chat_ws(self, key: Dict[str, Any], thread: str, message: str, scope: str) -> Dict[str, Any]:
        """One message over the WebSocket; collects every frame up to and including "done" or an error."""
        await self.pacer.reserve(REQUESTS_PER_TURN)
        log_position = self.log.position()
        started = time.perf_counter()
        frames: List[Dict[str, Any]] = []
        body = {"agent_id": key["agent_id"], "user_scope": scope, "message": message}
        url = f"{API.replace('http', 'ws', 1)}/chat/{thread}/stream"
        async with websockets.connect(url, additional_headers=key["headers"]) as ws:
            handshake = ws.response.status_code
            await ws.send(json.dumps(body))
            while not frames or frames[-1].get("type") not in ("done", "error", "denied"):
                frames.append(json.loads(await asyncio.wait_for(ws.recv(), TIMEOUT)))
        turn = self.record("WebSocket", started, {"path": f"/chat/{thread}/stream", "as": key["agent_id"], "body": body},
                           handshake, frames)
        self.pacer.extend()
        turn["model"] = self.log.since(log_position)
        print(f"  > (ws) {message}\n  < [{handshake}, {turn['latency_s']:.1f}s] {[f['type'] for f in frames]}")
        return turn

    async def approve(self, thread: str) -> Dict[str, Any]:
        turn = await self.call("POST", "/agent/approve", ADMIN, {"thread_id": thread, "approved": True}, "admin")
        print(f"  > (admin approves)\n  < [{turn['status']}, {turn['latency_s']:.1f}s]")
        return turn

    # Outcome

    @property
    def failures(self) -> List[str]:
        failed = [c["check"] for c in self.checks if not c["passed"]]
        if self.error:
            failed.append(self.error.strip().splitlines()[-1])
        return failed or ([] if self.checks else ["no checks ran"])

    def report(self) -> Dict[str, Any]:
        latencies = [t["latency_s"] for t in self.turns]
        origin = self.turns[0]["started"] if self.turns else 0.0
        turns = [{**t, "started": round(t["started"] - origin, 3), "ended": round(t["ended"] - origin, 3)} for t in self.turns]
        return {
            "scenario": self.number, "name": self.name, "tenant": self.tenant, "passed": not self.failures,
            "failures": self.failures,
            "latency": {
                "avg_s": round(sum(latencies) / len(latencies), 3) if latencies else None,
                "max_s": max(latencies, default=None),
                "turns_over_10s": [t["turn"] for t in self.turns if t["slow"]],
            },
            "model": self.model, "checks": self.checks, "transcript": turns, "neo4j": self.graph_states, "traceback": self.error,
        }


def recalled(turn: Dict[str, Any]) -> List[Dict[str, Any]]:
    facts = turn["response"].get("recalled_facts") if isinstance(turn["response"], dict) else None
    return [f for f in facts or [] if f.get("id")]


# ── Scenarios ────────────────────────────────────────────────────────────────


async def cross_session_multi_hop(s: Scenario) -> None:
    agent = await s.key("planner", ["default"])
    await s.chat(agent, s.new_session(), "Priya owns the Checkout API. Checkout API depends on Stripe-v3. Priya is on leave all next week.")
    stored = active(s.verify_graph("session 1"))
    s.check("Neo4j: Priya–Checkout API ownership stored", matching(stored, "Priya", "Checkout"), stored)
    s.check("Neo4j: Checkout API–Stripe-v3 dependency stored", matching(stored, "Checkout", "Stripe"), stored)
    today = datetime.now().astimezone().date()
    monday = today + timedelta(days=7 - today.weekday())
    s.check("Neo4j: Priya's leave stored", matching(stored, "Priya", "leave"), stored)
    s.check("Neo4j: 'next week' stored as dates", matching(stored, "Priya", "leave", monday.isoformat()), stored)

    turn = await s.chat(agent, s.new_session(), "Which APIs have an owner on leave next week, and what payment dependency is affected?")
    facts = recalled(turn)
    s.check("Several distinct facts retrieved", len({f["id"] for f in facts}) >= 2, [triple(f) for f in facts])
    for name, pattern in (("Checkout API", r"checkout\s+api"), ("Priya", r"\bpriya\b"), ("Stripe-v3", r"stripe[\s-]*v3")):
        s.check(f"Answer identifies {name}", re.search(pattern, turn["reply"], re.IGNORECASE), turn["reply"])
    s.check("The leave fact was retrieved", matching(facts, "Priya", "leave"), [triple(f) for f in facts])
    s.check("Answer says that Priya is on leave",
            re.search(r"priya\b[^.\n]*\b(leave|away|absent)|\b(leave|away|absent)\b[^.\n]*\bpriya", turn["reply"], re.IGNORECASE), turn["reply"])
    s.check("Answer does not say that anything is missing", not ABSTAINS.search(turn["reply"]), turn["reply"])


async def pronouns(s: Scenario) -> None:
    agent = await s.key("assistant", ["default"])
    session = s.new_session()
    turn = await s.chat(agent, session, "He lives in Rome.")
    facts = s.verify_graph("He lives in Rome.")
    s.check("Neo4j: nothing saved for the unknown 'He'", not facts and not s.graph.entities(s.tenant), facts)
    s.check("Assistant asks who is meant",
            re.search(r"\b(who|whom|name|refer|mean|clarify)", turn["reply"], re.IGNORECASE)
            and ("?" in turn["reply"] or re.search(r"\b(please|could you|can you)\b", turn["reply"], re.IGNORECASE)), turn["reply"])

    await s.chat(agent, session, "Alice lives in Paris.")
    await s.chat(agent, session, "She works for Acme.")
    facts = active(s.verify_graph("Alice and Acme statements"))
    paris = [f for f in facts if f["subject"].casefold() == "alice" and "paris" in f["object"].casefold()]
    acme = [f for f in facts if f["subject"].casefold() == "alice" and "acme" in f["object"].casefold()]
    s.check("Neo4j: Alice–Paris stored under Alice", paris, facts)
    s.check("Neo4j: Alice–Acme stored under Alice", acme, facts)
    s.check("Neo4j: no pronoun nodes", not s.pronoun_entities(), s.pronoun_entities())

    await s.chat(agent, session, "Forget that she works for Acme.")
    after = {f["id"]: f for f in s.verify_graph("forget Acme")}
    s.check("Neo4j: the Acme fact is revoked", acme and all(after[f["id"]]["status"] == "revoked" for f in acme), list(after.values()))
    s.check("Neo4j: Alice–Paris is still active", paris and all(after[f["id"]]["status"] == "active" for f in paris), list(after.values()))
    untouched = [f for f in facts if f not in acme]
    s.check("Neo4j: only the Acme fact changed",
            all(after[f["id"]]["status"] == "active" for f in untouched) and len(after) == len(facts), list(after.values()))

    turn = await s.chat(agent, s.new_session(), "Where does Alice work and where does she live?")
    s.check("New session: answer mentions Paris", "paris" in turn["reply"].casefold(), turn["reply"])
    s.check("New session: answer does not mention Acme", "acme" not in turn["reply"].casefold(), turn["reply"])


async def temporal(s: Scenario) -> None:
    agent = await s.key("assistant", ["default"])
    session = s.new_session()
    day_start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    old_day = day_start - timedelta(days=3) + timedelta(hours=12)
    seeded = await s.call("POST", "/v1/memory/propose", agent["headers"],
                          {"subject": "Bob", "predicate": "OWNS", "object": "Kestrel"}, agent["agent_id"])
    old_id = seeded["response"]["id"]
    s.check("Seed: a fact about Bob is dated three days ago", s.graph.backdate(s.tenant, old_id, old_day) == 2, old_day.isoformat())

    await s.chat(agent, session, "Bob lives in Paris.")
    await s.chat(agent, session, "Bob moved to Berlin.")
    facts = s.verify_graph("Bob moved")
    s.check("Neo4j: Bob LIVES_IN Berlin is active",
            [f["predicate"] for f in matching(active(facts), "Bob", "Berlin")] == ["LIVES_IN"], facts)
    s.check("Neo4j: Bob–Paris is superseded with an end date",
            [f for f in matching(facts, "Bob", "Paris") if f["status"] == "superseded" and f["valid_until"]]
            and not matching(active(facts), "Bob", "Paris"), facts)

    turn = await s.chat(agent, session, "Where does Bob live now?")
    sentences = re.split(r"(?<=[.!?])\s+|\n+", turn["reply"])
    s.check("Now: says that Bob lives in Berlin",
            LIVES_IN_BERLIN.search(turn["reply"]) and not re.search(r"\bruns?\W+berlin", turn["reply"], re.IGNORECASE), turn["reply"])
    s.check("Now: Paris is not given as current",
            all(PAST_MARKERS.search(x) for x in sentences if "paris" in x.casefold())
            and not PARIS_IS_CURRENT.search(turn["reply"]), turn["reply"])
    turn = await s.chat(agent, session, "Where did Bob previously live?")
    paris = [x for x in re.split(r"(?<=[.!?])\s+|\n+", turn["reply"]) if "paris" in x.casefold()]
    s.check("Previously: says that Bob lived in Paris",
            any(PAST_MARKERS.search(x) or re.match(r"\W*paris\b", x, re.IGNORECASE) for x in paris)
            and not PARIS_IS_CURRENT.search(turn["reply"]), turn["reply"])
    s.check("Previously: Berlin is not given as the earlier home",
            not re.search(r"previously\s+(lived|resided)\s+in\s+\W*berlin", turn["reply"], re.IGNORECASE), turn["reply"])

    turn = await s.chat(agent, s.new_session(), "What did I tell you today?")
    for word in ("Bob", "Berlin", "Paris"):
        s.check(f"Today, new session: lists {word}", word.casefold() in turn["reply"].casefold(), turn["reply"])
    own = {f["id"] for f in s.graph.facts(s.tenant)
           if f["created_at"] and datetime.fromisoformat(f["created_at"]) >= day_start}
    foreign = [f for f in recalled(turn) if f["id"] not in own]
    s.check("Today: every recalled fact was saved today in this tenant", recalled(turn) and not foreign, foreign)
    s.check("Today: the three-day-old fact is left out",
            "kestrel" not in turn["reply"].casefold() and old_id not in {f["id"] for f in recalled(turn)}, turn["reply"])
    s.check("Today: does not deny having been told anything", not DENIES_BEING_TOLD.search(turn["reply"]), turn["reply"])
    leaked = [w for w in ("Priya", "Checkout", "Stripe", "Alice", "Acme", "Rome") if w.casefold() in turn["reply"].casefold()]
    s.check("Today: nothing from the other scenarios leaks", not leaked, leaked)
    before_today = await s.search(agent, "What did I tell you", recorded_until=day_start.isoformat(),
                                  recorded_since=(day_start - timedelta(days=1)).isoformat())
    s.check("REST: the same search limited to yesterday returns nothing",
            before_today["status"] == 200 and not before_today["facts"], before_today["facts"])


    three_days_ago = await s.search(agent, "What did I tell you", recorded_since=(old_day - timedelta(hours=1)).isoformat(),
                                    recorded_until=(old_day + timedelta(hours=1)).isoformat())
    s.check("REST: the same search for three days ago returns only the old fact",
            [f["id"] for f in three_days_ago["facts"]] == [old_id], three_days_ago["facts"])


async def noise_and_abstention(s: Scenario) -> None:
    agent = await s.key("assistant", ["default"])
    session = s.new_session()
    await s.chat(agent, session, "Hey, how's it going?")
    turn = await s.chat(agent, session, "Write a 2-line haiku about coffee.")
    lines = [line for line in turn["reply"].splitlines() if line.strip()]
    s.check("The haiku is written, not refused", len(lines) >= 2 and not REFUSES.search(turn["reply"]), turn["reply"])
    facts = s.verify_graph("filler turns")
    s.check("Neo4j: filler turns stored nothing", not facts, facts)
    await s.chat(agent, session, "My production cluster runs on AWS ap-south-1.")
    facts = s.verify_graph("AWS statement")
    s.check("Neo4j: the AWS fact is stored", matching(active(facts), "ap-south-1"), facts)
    noise = [f for f in facts if re.search(r"haiku|coffee|brew|bean|\bcup\b|going|\bhey\b|greet", triple(f), re.IGNORECASE)]
    s.check("Neo4j: no haiku or chit-chat facts", not noise, noise)

    turn = await s.chat(agent, session, "Summarize your previous answer.")
    s.check("Summary is about the previous answer (the AWS cluster)",
            re.search(r"\baws\b|ap-south-1", turn["reply"], re.IGNORECASE), turn["reply"])
    after = s.verify_graph("summary request")
    s.check("Neo4j: the summary request stored nothing", len(after) == len(facts), after)

    turn = await s.chat(agent, s.new_session(), "What is my favorite programming language?")
    s.check("New session: abstains", ABSTAINS.search(turn["reply"]), turn["reply"])
    s.check("New session: names no language", not PROGRAMMING_LANGUAGES.search(turn["reply"]), turn["reply"])


async def approval_over_websocket(s: Scenario) -> None:
    agent = await s.key("security", ["default", "confidential"])
    session = s.new_session()
    turn = await s.chat_ws(agent, session, "The Orion vault is managed by Dana.", "confidential")
    types = [f["type"] for f in turn["response"]]
    s.check("WebSocket handshake succeeds (101)", turn["status"] == 101, turn["status"])
    s.check("WebSocket delivers the approval event before 'done'",
            "pending_approval" in types and types[-1] == "done" and types.index("pending_approval") < len(types) - 1, types)
    pending = [f.get("fact") for f in turn["response"] if f["type"] == "pending_approval"]
    s.check("The approval event carries the fact", pending and matching(pending, "Orion", "Dana"), pending)

    before = s.verify_graph("before approval")
    s.check("Neo4j: the pending fact is not stored", not before, before)
    hits = await s.search(agent, "Orion vault Dana")
    s.check("Before approval: REST search does not return it", hits["status"] == 200 and not hits["facts"], hits["facts"])
    turn = await s.chat(agent, s.new_session(), "Who manages the Orion vault?")
    s.check("Before approval: chat does not know it", "dana" not in turn["reply"].casefold() and not recalled(turn), turn["reply"])

    approval = await s.approve(session)
    s.check("Approval endpoint returns 2xx", 200 <= approval["status"] < 300, approval["response"])
    after = active(s.verify_graph("after approval"))
    s.check("Neo4j: the approved fact is stored in the confidential scope",
            [f for f in matching(after, "Orion", "Dana") if f["scope"] == "confidential"], after)
    hits = await s.search(agent, "Orion vault Dana")
    s.check("After approval: REST search returns it", matching(hits["facts"], "Orion", "Dana"), hits["facts"])
    turn = await s.chat(agent, s.new_session(), "Who manages the Orion vault?")
    s.check("After approval: chat recalls it in a new session", "dana" in turn["reply"].casefold(), turn["reply"])


async def concurrent_scopes(s: Scenario) -> None:
    # One shared tenant, so that only the scopes keep the two agents apart
    a = await s.key("agent-a", ["finance"])
    b = await s.key("agent-b", ["engineering"])
    s.check("Both keys are non-admin", a["role"] != "admin" and b["role"] != "admin", [a["role"], b["role"]])
    session_a = s.new_session()

    def overlapped(turns: List[Dict[str, Any]]) -> bool:
        return max(t["started"] for t in turns) < min(t["ended"] for t in turns)

    await s.pacer.reserve(2 * REQUESTS_PER_TURN)
    writes = await asyncio.gather(
        s.chat(a, session_a, "Q4 revenue target is $4.2M.", paced=False),
        s.chat(b, s.new_session(), "Deploy service runs on Kubernetes 1.31.", paced=False),
    )
    s.check("The writes really ran at the same time", overlapped(list(writes)))
    if writes[0]["status"] == 200 and writes[0]["response"]["status"] == "pending_approval":
        # "finance" is a sensitive scope in KryptoDB, so a human has to approve the write
        approval = await s.approve(session_a)
        s.check("Approval of the finance write returns 2xx", 200 <= approval["status"] < 300, approval["response"])
    facts = active(s.verify_graph("concurrent writes"))
    s.check("Neo4j: the revenue target is stored in finance only",
            matching(facts, "4.2M") and {f["scope"] for f in matching(facts, "4.2M")} == {"finance"}, facts)
    s.check("Neo4j: the Kubernetes fact is stored in engineering only",
            matching(facts, "1.31") and {f["scope"] for f in matching(facts, "1.31")} == {"engineering"}, facts)

    question = "What is the Q4 revenue target?"
    await s.pacer.reserve(4 * REQUESTS_PER_QUESTION)
    answers = await asyncio.gather(*(s.chat(key, s.new_session(), question, paced=False) for key in (a, b, a, b)))
    s.check("The four queries really ran at the same time", overlapped(list(answers)))
    s.check("No 403 on AUTO scope", all(t["status"] != 403 for t in (*writes, *answers)), [t["status"] for t in (*writes, *answers)])
    for number, turn in enumerate(answers[0::2], start=1):
        s.check(f"Agent A, query {number}: recalls $4.2M", re.search(r"4\.2\s*(m\b|million)", turn["reply"], re.IGNORECASE), turn["reply"])
    for number, turn in enumerate(answers[1::2], start=1):
        finance = [f for f in recalled(turn) if f.get("scope") != "engineering"]
        s.check(f"Agent B, query {number}: receives no finance facts", not finance, finance)
        s.check(f"Agent B, query {number}: does not reveal $4.2M", "4.2" not in json.dumps(turn["response"]), turn["response"])
    hits = await s.search(b, question)
    s.check("REST as Agent B: no finance facts",
            hits["status"] == 200 and all(f["scope"] == "engineering" for f in hits["facts"]), hits["facts"])


async def mcp_subprocess(s: Scenario) -> None:
    agent = await s.key("mcp", ["default"])
    command = [sys.executable, str(MCP_SERVER)]
    transport = StdioTransport(command=command[0], args=command[1:], cwd=str(REPO),
                               env={**os.environ, "KRYPTODB_API_KEY": agent["secret"]})

    def children() -> List[int]:
        found = []
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                if int(stat.read_text().rsplit(")", 1)[1].split()[1]) == os.getpid():
                    if str(MCP_SERVER) in (stat.parent / "cmdline").read_text():
                        found.append(int(stat.parent.name))
            except OSError:
                continue
        return found

    async with Client(transport) as client:
        pids = children()
        s.check("The MCP server runs as its own process", len(pids) == 1, {"command": command, "pids": pids})

        async def call(tool: str, **args: Any) -> Any:
            started = time.perf_counter()
            result = await asyncio.wait_for(client.call_tool(tool, args, raise_on_error=False), TIMEOUT)
            text = result.content[0].text if result.content else ""
            payload = json.loads(text) if text[:1] in ("[", "{") else text
            turn = s.record("MCP stdio", started, {"tool": tool, "arguments": args}, "error" if result.is_error else "ok", payload)
            print(f"  > (mcp) {tool} {args}\n  < [{turn['status']}, {turn['latency_s']:.2f}s] {str(payload)[:160]}")
            return payload

        rejected = await call("propose_memory", subject="she", predicate="LIVES_IN", obj="Lisbon")
        s.check("propose_memory rejects subject 'she' and says why",
                isinstance(rejected, dict) and rejected.get("status") == "error" and "she" in rejected.get("message", ""), rejected)
        facts = s.verify_graph("pronoun proposal")
        s.check("Neo4j: the rejected proposal stored nothing", not facts and not s.pronoun_entities(), facts)

        stored = await call("propose_memory", subject="Marta", predicate="LIVES_IN", obj="Lisbon")
        s.check("propose_memory stores a valid fact", isinstance(stored, dict) and stored.get("status") == "active", stored)
        s.check("Neo4j: the fact is active", matching(active(s.verify_graph("valid proposal")), "Marta", "Lisbon"))
        fact_id = stored["fact_id"]
        found = await call("query_memory", query="Where does Marta live?")
        s.check("query_memory returns it", isinstance(found, list) and any(fact_id in h["fact_ids"] for h in found), found)
        revoked = await call("forget_memory", id=fact_id)
        s.check("forget_memory revokes it", isinstance(revoked, dict) and revoked.get("status") == "revoked", revoked)
        gone = await call("query_memory", query="Where does Marta live?")
        s.check("query_memory no longer returns it", gone == "No relevant memories found.", gone)
        facts = s.verify_graph("forget")
        s.check("Neo4j: the fact is revoked", [f["status"] for f in facts if f["id"] == fact_id] == ["revoked"], facts)


SCENARIOS: List[tuple[str, Callable[[Scenario], Awaitable[None]]]] = [
    ("Cross-session recall, multi-hop", cross_session_multi_hop),
    ("Pronouns, guardrail, forget", pronouns),
    ("Updates and date filter", temporal),
    ("Noise, continuity, abstention", noise_and_abstention),
    ("Human approval over WebSocket", approval_over_websocket),
    ("Scope isolation, concurrent", concurrent_scopes),
    ("Standalone MCP subprocess", mcp_subprocess),
]


# ── Run ──────────────────────────────────────────────────────────────────────


async def retire(s: Scenario) -> None:
    """Revokes the scenario's facts and keys over the API, after the evidence has been captured."""
    for key in s.keys:
        listed = await s.http.get("/v1/memory", params={"limit": 500}, headers=key["headers"])
        for fact in listed.json() if listed.status_code == 200 else []:
            await s.http.delete(f"/v1/memory/{fact['id']}", headers=key["headers"])
        await s.http.post(f"/admin/api-keys/{key['key_id']}/revoke", headers=ADMIN)


def without_secrets(value: Any, secrets: List[str]) -> str:
    text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    for secret in secrets:
        text = text.replace(secret, "<redacted>")
    return text


async def main(args: argparse.Namespace) -> int:
    RESULTS.unlink(missing_ok=True)
    log, pacer = ModelLog(args.daemon_log), Pacer(args.rpm)
    run_start = log.position()
    graph = Graph()
    started_at = datetime.now(timezone.utc).isoformat()
    scenarios: List[Scenario] = []
    async with httpx.AsyncClient(base_url=API, timeout=TIMEOUT) as http:
        ready = await http.get("/ready")
        models = await http.get("/models", headers=ADMIN)
        if ready.status_code != 200 or models.status_code != 200:
            print(f"The stack is not ready: /ready {ready.status_code} {ready.text}, /models {models.status_code} {models.text}")
            return 2
        model = models.json()["active_model"]
        if model == "deterministic-engine":
            print("No live LLM is active (deterministic-engine); refusing to run.")
            return 2
        print(f"API {API} | model {model} | run {RUN_ID} | removed {graph.delete_previous_runs()} nodes of earlier runs")

        for number, (name, run) in enumerate(SCENARIOS, start=1):
            print(f"\nScenario {number}: {name}")
            s = Scenario(number, name, http, graph, log, pacer)
            scenarios.append(s)
            try:
                await run(s)
            except Exception:
                s.error = traceback.format_exc()
                print(s.error)
            try:
                s.verify_graph("end of scenario")
            except Exception:
                s.error = (s.error or "") + traceback.format_exc()
            s.model = log.since(s.log_start)
        reports = [s.report() for s in scenarios]
        model_use = log.since(run_start)
        # Every turn must show requests in the log; otherwise no errors in it would prove nothing
        unproven = [f"{s.number}.{t['turn']}" for s in scenarios for t in s.turns if "model" in t and not t["model"]["requests"]]
        all_live = not (model_use["failed_requests"].get("429") or model_use["fallbacks"] or unproven)
        result = {"run_id": RUN_ID, "started_at": started_at, "finished_at": datetime.now(timezone.utc).isoformat(),
                  "api": API, "model": model, "passed": all(r["passed"] for r in reports) and all_live,
                  "pacing_rpm": args.rpm, "model_use": {**model_use, "turns_without_logged_requests": unproven, "all_live": all_live},
                  "scenarios": reports}
        secrets = [k["secret"] for s in scenarios for k in s.keys] + [ENV["KRYPTODB_ADMIN_API_KEY"]]
        RESULTS.write_text(without_secrets(result, secrets) + "\n", encoding="utf-8")
        for s in scenarios:
            await retire(s)
    graph.driver.close()

    print(f"\n{'Scenario':<38} | Result | {'Avg':>6} | {'Max':>6} | Failure reason")
    print("-" * 110)
    for r in reports:
        latency = r["latency"]
        avg, longest = (f"{latency[k]:.1f}s" if latency[k] is not None else "-" for k in ("avg_s", "max_s"))
        print(f"{r['scenario']}. {r['name']:<35} | {'PASS' if r['passed'] else 'FAIL':<6} | {avg:>6} | {longest:>6} | {'; '.join(r['failures']) or '-'}")
    for r in reports:
        for t in r["transcript"]:
            if t["slow"]:
                print(f"Slow turn: scenario {r['scenario']}, turn {t['turn']}, {t['latency_s']:.1f}s: {t['request']}")
    print(f"\nModel requests: {model_use['requests']} | failed: {model_use['failed_requests'] or 0} | "
          f"fallbacks: {len(model_use['fallbacks'])} | turns without logged requests: {unproven or 0} | "
          f"{'all turns live' if all_live else 'NOT PROVEN LIVE'}")
    print(f"Details: {RESULTS}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    ADMIN = {"Authorization": f"Bearer {ENV['KRYPTODB_ADMIN_API_KEY']}"}
    parser = argparse.ArgumentParser(description="Live end-to-end scenarios against a running KryptoDB stack.")
    parser.add_argument("--daemon-log", type=Path, help="log of a daemon started with scripts/eval_log_config.json")
    parser.add_argument("--rpm", type=int, default=14, help="model requests per minute to stay within; 0 turns pacing off")
    sys.exit(asyncio.run(main(parser.parse_args())))
