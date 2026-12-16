<div align="center">
  <img src="./image.png?v=1" alt="KryptoDB Logo" width="100" height="100" />
  <h1>KryptoDB</h1>
  <p><i>High-Performance Multi-Agent GraphRAG & Memory Infrastructure on Neo4j</i></p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.12%2B-blue?logo=python&logoColor=white" alt="Python 3.12+">
    <img src="https://img.shields.io/badge/Neo4j-5.x-008CC1?logo=neo4j&logoColor=white" alt="Neo4j 5.x">
    <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white" alt="FastAPI">
    <img src="https://img.shields.io/badge/Protocol-FastMCP-000000" alt="FastMCP">
    <img src="https://img.shields.io/badge/Next.js-16.3-black?logo=next.js&logoColor=white" alt="Next.js">
    <img src="https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black" alt="React 19">
    <img src="https://img.shields.io/badge/Strict%20Eval-5%2F5%20Passed-brightgreen" alt="Strict Eval: 5/5 Passed">
    <img src="https://img.shields.io/badge/License-MIT-purple" alt="License: MIT">
  </p>
</div>

---

**KryptoDB** is a production-grade, modular memory infrastructure platform engineered specifically for autonomous multi-agent systems and enterprise AI applications. It combines native **Neo4j plaintext storage with dense vector (384-dim Cosine) and BM25 fulltext indexing**, hybrid **Reciprocal Rank Fusion (RRF)** with semantic seed fallback, bounded **2-hop Cypher traversal with cycle suppression**, scale-harmonized **composite reranking**, **bi-temporal state supersession & historical routing**, dynamic schema evolution, and a cardinality-aware **MemoryRecord conflict engine**.

KryptoDB exposes its graph memory substrate through unified **Model Context Protocol (FastMCP)** and **REST API** interfaces, backed by a real-time **Next.js Playground** for live memory exploration, query attribution, and access governance.

* **Live Playground (Vercel):** [https://krypto-db.vercel.app](https://krypto-db.vercel.app)
* **Live API (Render):** [https://kryptodb-api.onrender.com](https://kryptodb-api.onrender.com) ([`/health`](https://kryptodb-api.onrender.com/health), [`/ready`](https://kryptodb-api.onrender.com/ready))

---

<div align="center">
  <img src="./image-1.png?v=1" alt="KryptoDB Web Dashboard" style="max-width: 100%; border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,0.4);" />
</div>

---

## 🛠 Technologies & Core Stack

* **Backend & API Layer:** Python 3.12+, FastAPI, FastMCP, Uvicorn, Pydantic v2
* **Graph & Vector Engine:** Neo4j 5.x (Native Vector Indexing on Entities & Relationships, Lucene Fulltext, Cypher Traversal)
* **Embeddings & Reranking:** SentenceTransformers (`all-MiniLM-L6-v2`, 384 dimensions), Cross-Encoder (`ms-marco-MiniLM-L-6-v2`), Reciprocal Rank Fusion ($k=60$)
* **Agent Runtime & Storage:** LangGraph State Machine, SQLite Checkpointer, Human-In-The-Loop (HITL) Write Gating
* **LLM Engine & Transport:** Google Gemini 3.5 (`gemini-3.5-flash-lite`), LangChain Google GenAI, Deterministic Offline Mock Engine, Real-Time WebSocket Streaming (`/chat/{thread_id}/stream`)
* **Frontend Web Dashboard:** Next.js 16 (Turbopack), React 19, TypeScript, Tailwind CSS, HTML canvas graph
* **Architecture Verification:** `import-linter` (strictly enforcing layered boundary constraints)

---

## ⬡ Architecture & System Design

```mermaid
flowchart TD
    subgraph Consumers ["Consumers & Agents"]
        Agent_MCP["AI Agents (Claude / Cursor / Windsurf / LangGraph)"]
        Client_App["Web Applications & Microservices"]
        UI_Dash["KryptoDB Next.js Dashboard"]
    end

    subgraph Interfaces ["Ingress Layer"]
        MCP_Server["FastMCP Protocol Server<br/>(propose_memory, query_memory, list_memories, correct_memory, forget_memory)"]
        REST_API["FastAPI REST Engine<br/>(/v1/memory/*, /v1/events, /healthz, legacy routes)"]
    end

    subgraph Core ["Application Core"]
        Context["RequestContext & FilterBuilder Choke Point"]
        Ret_Svc["Retrieval Service (Hybrid RRF + Cypher 2-Hop + 3-Stage Reranker)"]
        Mem_Svc["Memory Service (Conflict Engine + Predicate Registry + Entity Resolution)"]
        Episodic_Svc["Episodic Layer (Events & Conversation Summaries)"]
        Embed_Svc["Resilient Embedding Queue & Versioning"]
    end

    subgraph Ports ["Core Ports / Protocols"]
        Port_Mem["MemoryStore Protocol<br/>• search_entities & add_entity<br/>• write_fact & atomic_supersede<br/>• revoke & revoke_by_user<br/>• traverse_2hop"]
        Port_Evt["EventStore Protocol<br/>• append & list_by_session"]
        Port_Emb["Embedder Protocol<br/>• embed & embed_batch"]
        Port_Rer["Reranker Protocol<br/>• rerank"]
    end

    subgraph Infrastructure ["Infrastructure Layer"]
        Neo4j_DB[("Neo4j Graph Store<br/>• Centralized Queries (queries.py)<br/>• Entity & Fact Vector Indexes (384-dim Cosine)<br/>• Entity Name & Fact Text BM25 Indexes")]
        SQLite_DB[("SQLite Checkpointer<br/>(Durable Thread State)")]
    end

    Agent_MCP --> MCP_Server
    Client_App --> REST_API
    UI_Dash --> REST_API

    MCP_Server --> Core
    REST_API --> Core

    Core --> Ports
    Port_Mem -.-> Infrastructure
    Port_Evt -.-> Infrastructure
    Port_Emb -.-> Infrastructure
    Port_Rer -.-> Infrastructure

    Ports --> Neo4j_DB
    Ports --> SQLite_DB
```

### Architectural Principles

1. **Unified Core Behind Dual Ingress:** MCP tools and REST endpoints call the exact same application core services (`MemoryService`, `RetrievalService`, `EventStore`). Interfaces contain no business logic.
2. **Native Graph Storage with Dense Vector Indexing:** Nodes and edges are modeled directly in Neo4j (`:Entity`, `:Event`, `:Episode`, `[:FACT]`), unlocking native fulltext Lucene search (`entity_name_ft`, `fact_text_ft`) and vector similarity indexes (`entity_embedding_idx`, `fact_embedding_idx`, `episode_embedding_idx`).
3. **Single Choke Point for All Queries:** Every Cypher query and filter passes through `RequestContext -> FilterBuilder.build()`, ensuring centralized enforcement of `tenant_id`, scope claims, active status, and temporal validity windows (`valid_from` $\le$ now $<$ `valid_until`).
4. **Hybrid Reciprocal Rank Fusion (RRF):** Dense cosine similarity and BM25 keyword matching are combined via rank reciprocal scoring. Candidate entities are fused using rank reciprocal scoring ($k=60$) to eliminate scale distortions:
   $$\text{RRF}(d) = \sum_{m \in \{\text{vector}, \text{bm25}\}} \frac{1}{60 + \text{rank}_m(d)}$$
5. **Stratified 2-Hop Cypher Traversal:** Seed entities trigger bidirectional relationship discovery with cycle suppression ($s \ne t \land s \ne \text{mid} \land \text{mid} \ne t$) and hub degree suppression ($\le 50$), ensuring direct facts do not starve associative multi-hop insights.
6. **Scale-Harmonized Composite Scoring:** Candidate paths are reranked using relevance ($[0, 1]$: shared words or, with `KRYPTODB_USE_REAL_EMBEDDINGS=1`, similarity of meaning if higher), mean path confidence, exponential recency decay, and a single controlled hop penalty:
   $$\text{FinalScore}(P) = w_{\text{rel}} \cdot S_{\text{relevance}} + w_{\text{conf}} \cdot \overline{C}(P) + w_{\text{rec}} \cdot \text{Recency}(P) - \lambda_{\text{hop}} \cdot (\text{hops} - 1)$$
7. **Verifiable Provenance Chains:** Every returned memory contains causal hop steps: `(Source) -[Predicate]-> (Target)` with confidence weights and verifiable citation tags (`[Scope: ..., Edge: ...]`).
8. **Write-Time Contradiction Engine:** Fact proposals evaluate against a `PredicateRegistry` enforcing cardinality:
   - **`ONE` (Functional):** Relations like `LIVES_IN`, `WORKS_FOR` (per ADR 0002), or `IS_CEO_OF`. A higher-confidence new fact supersedes existing active facts.
   - **`MANY` (Relational):** Relations like `MEMBER_OF`, `CONTRIBUTES_TO`, `OWNS`, or `HAS_ADMIN_ACCESS`. Multiple targets coexist happily.
9. **Conservative Identity Resolution:** Auto-merges strictly on exact normalized name match (`norm_name` unique constraint). Fuzzy matches ($\ge 0.92$) generate `POSSIBLE_SAME_AS` candidate records for human or LLM review.
10. **Quote Verification:** Fact proposals with a citation quotation must match an exact substring in the source conversation turn, eliminating hallucinated attributions.

---

## 📊 Benchmark & Evaluation Results

KryptoDB was evaluated against a 50-query gold standard benchmark suite (`tests/eval/queries.jsonl`) featuring complex multi-hop queries, synonyms, exact entities, conversation recall, superseded facts, negative queries, and tenant isolation:

| Metric | Phase 0 Baseline | Final Benchmark | Status | Delta |
| :--- | :--- | :--- | :--- | :--- |
| **Overall Mean Recall@10** | 0.7455 | **0.7270** | ✅ Validated | **-2.48%** |
| **Overall Mean Precision@10**| 0.3840 | **0.3998** | ✅ Passed | **+4.11%** |
| **Overall Mean nDCG@10** | 0.9960 *(pre-dedup)* | **0.7091** *(deduped)* | ✅ Fixed [0, 1] | Deduped |
| **Overall Mean MRR** | 0.7462 | **0.7833** | ✅ Passed | **+4.97%** |
| **Multi-Hop Recall@10** | 0.5425 | **0.6700** | ✅ Passed | **+23.50%** |
| **Multi-Hop Precision@10** | 0.5500 | **0.7550** | ✅ Passed | **+37.27%** |
| **Multi-Hop MRR** | 0.6667 | **0.8000** | ✅ Passed | **+20.00%** |
| **Synonym Recall@10** | 0.7833 | **0.7667** | ✅ Validated | **-2.12%** |
| **Conversation Recall@10** | 0.7167 | **0.4167** | ⚠️ Needs multi-turn tuning | -41.86% |
| **p50 Latency (ms)** *(all-MiniLM-L6-v2 CPU)* | 0.32 ms *(fake)* | **33.20 ms** *(real)* | ✅ Unmocked CPU | Production |
| **p95 Latency (ms)** *(all-MiniLM-L6-v2 CPU)* | 0.46 ms *(fake)* | **84.61 ms** *(real)* | ✅ Unmocked CPU | Production |
| **RAMVectorIndex Rebuild (100 facts)** | — | **3.26 ms** *(top-10 p50: 10.55 ms)* | ✅ Encrypted Mode | In-memory |

Run the retrieval benchmark locally:
```bash
PYTHONPATH=. uv run python scripts/run_eval_benchmark.py tests/eval/final_benchmark.json
```

These figures come from a recorded run and were not re-measured for v0.3.

### Strict Autonomous Agent Evaluation (Meta-Llama 3.3 70B Instruct)

KryptoDB was verified against `scripts/eval_kryptodb_strict.py` validating stateful graph extraction, bi-temporal routing, and scale limits under realistic LLM completions with dynamic schema evolution:

| Test | Objective | Status | Latency | Verification Invariant |
| :--- | :--- | :---: | :---: | :--- |
| **Test 1: Co-Reference & Alias Extraction** | Multi-turn coreference resolution | ✅ **PASSED** | 290.83 ms | Resolves pronouns (`She`, `He`) and aliases (`Dr. Chen`) to canonical entities. |
| **Test 2: Directed Dependency Polarity** | Upstream vs downstream graph traversal | ✅ **PASSED** | 10.70 ms | Guarantees directional precision without subject/object inversion. |
| **Test 3: 2-Hop Bridge Discovery** | Zero-lexical overlap association | ✅ **PASSED** | 26.78 ms | Discovers associative bridges via semantic vector seed fallback. |
| **Test 4: Bi-Temporal State Supersession**| Retrospective state routing | ✅ **PASSED** | 22.59 ms | Accurately distinguishes current active state vs superseded historical state. |
| **Test 5: Dense Hub Distractor Suppression**| Needle in a 500-event haystack | ✅ **PASSED** | 231.93 ms | Sub-second extraction of critical credentials from dense distractor hubs. |

Run the strict evaluation benchmark locally:
```bash
uv run python scripts/eval_kryptodb_strict.py
```

---

## 🖥 Web Dashboard & Visualizer (`ui/`)

KryptoDB includes a Next.js 16 and React 19 web application (`/playground`) structured as a 3-tab console plus a floating **Agent Activity** chat drawer:

* **Graph Explorer:** Custom radial canvas graph grouped by scope, with zoom, pan, collapsible clusters, highlighted 2-hop search paths, and a **Propose Fact** modal with live conflict warnings for `Cardinality.ONE` predicates.
* **Interactive Hybrid Search & Provenance Console:** Query memory in natural language, inspect ranked attribution cards and score pills, and jump directly to highlighted nodes.
* **Entity & Fact Inspector:** Inspect embedding status, tenant boundary, cardinality, confidence, and perform single-click fact revocations (`DELETE /v1/memory/{id}`).
* **Agents & Keys:** Connect with `KRYPTODB_ADMIN_API_KEY`, manage system agents, update allowed scopes, and mint/revoke Bearer API keys (`kdb-...`).
* **Audit Log:** Filter the hash-chained audit ledger (agent keys see their own tenant).
* **Agent Activity (Chat):** Real-time WebSocket chat (`/chat/{thread_id}/stream`) with inline fact pills and human-in-the-loop write approvals.

---

## ⚡ Quickstart & Setup Guide

### 1. Prerequisites
* **Python:** 3.12+ (managed with [`uv`](https://docs.astral.sh/uv/))
* **Node.js:** 20+ and `npm`
* **Neo4j:** 5.x local (`bolt://localhost:7687`) or **Neo4j AuraDB** (`neo4j+s://<id>.databases.neo4j.io`)
* **Docker:** runs Neo4j, or the complete stack.

### 2. Clone and Setup Environment

```bash
git clone https://github.com/HarK-github/KryptoDB.git
cd KryptoDB

# Create environment configuration
cp .env.example .env
```

Set `KRYPTODB_ADMIN_API_KEY` in `.env`; the daemon refuses to start without it:
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```
The other defaults work as they are: plaintext storage and the offline `deterministic-engine`. To chat with a real model, set `LLM_MODEL` and its key (Gemini, or an OpenAI-compatible endpoint via `OPENAI_BASE_URL` for model names that start with `gpt-`):
```ini
LLM_MODEL=gemini-3.5-flash-lite
GEMINI_API_KEY=your_gemini_api_key
# Or OpenAI / OpenAI-compatible (e.g. CoArena):
# LLM_MODEL=gpt-4o-mini
# OPENAI_API_KEY=your_api_key
# OPENAI_BASE_URL=https://coarena.ai/api/v1
```

If hosting the UI on a separate origin (such as Vercel), set `KRYPTODB_CORS_ORIGINS` on the backend and `NEXT_PUBLIC_KRYPTODB_URL` on the frontend:
```ini
KRYPTODB_CORS_ORIGINS=https://krypto-db.vercel.app,http://localhost:3000
NEXT_PUBLIC_KRYPTODB_URL=https://kryptodb-api.onrender.com
```

Start Neo4j (skip if using Neo4j AuraDB):
```bash
docker compose up -d neo4j
```

### 3. Start the Backend Daemon

```bash
# Sync dependencies and run the FastAPI daemon
uv run uvicorn kryptodb.daemon.app:app --host 0.0.0.0 --port 8000 --reload
```
* Backend API Documentation: `http://localhost:8000/docs`
* Health & Readiness Checks: `http://localhost:8000/health`, `http://localhost:8000/ready`, `http://localhost:8000/healthz`

### 4. Start the Web Dashboard

```bash
cd ui
npm install
npm run dev
```
* Dashboard UI: `http://localhost:3000` (or `http://localhost:3000/playground`)

Paste the admin key under **Agents & Keys** (`Connect Admin`), then create a key for each agent.

### Or run everything in Docker

With `KRYPTODB_ADMIN_API_KEY` and `NEO4J_PASSWORD` set in `.env`:
```bash
docker compose -f kryptodb-compose.yml up -d --build
```
The dashboard on port 3000 forwards API calls to the daemon. Data is kept in Docker volumes.

> **Storage:** use plaintext mode. Encrypted mode is experimental: listing, multi-scope search and revoke, events and forget-user are incomplete.

### 5. Run Verification & Test Suites

```bash
# 1. Verify clean architecture boundaries (contracts: 2 kept, 0 broken)
uv run lint-imports

# 2. Run the test suite. Live tests skip without Neo4j unless KRYPTODB_REQUIRE_LIVE_TESTS=1
uv run pytest

# 3. Run 8-tier benchmark suite (T0-T7 latency, multi-hop, cardinality)
uv run pytest tests/eval/test_tiered_benchmark.py -v

# 4. Run end-to-end memory engine validation (supersession, temporal, isolation)
uv run pytest tests/eval/test_memory_engine_e2e.py -v

# 5. Run Strict 5-Test Evaluation Benchmark (Meta-Llama 3.3 70B / OpenRouter)
uv run python scripts/eval_kryptodb_strict.py

# 6. Run contract parity suite (MCP vs REST)
uv run pytest tests/unit/interfaces/test_contract_parity.py -v
```

---

## 🔄 Schema Migration Utility

To re-index or migrate database exports into the native GraphRAG schema:

```bash
# Dry run: inspect records without modifying data
PYTHONPATH=. uv run python scripts/migrate_to_plaintext.py --dry-run

# Live execution: populate plaintext and vector fields
PYTHONPATH=. uv run python scripts/migrate_to_plaintext.py --live
```

---

## 📡 REST API Reference

Headers:
- `X-Tenant-ID`: Tenant to act in. Only admin keys can choose one; agent keys always use their own.
- `Authorization: Bearer <key>`: Required. The admin key, or an agent key, which fixes the tenant, role and scopes

### Unified `/v1` Memory Endpoints

| Method | Endpoint | Description | Request Body / Parameters |
| :--- | :--- | :--- | :--- |
| `POST` | `/v1/memory/propose` | Propose candidate fact with quote verification | `{"subject": "Alice", "predicate": "MANAGES", "target": "Bob", "scope": "default", "confidence": 0.95, "quote_substring": "...", "source_event_id": "..."}` |
| `POST` | `/v1/memory/names` | Answer a question about a name; `same_as: null` means none of the options | `{"name": "Bob", "options": ["Bob Smith"], "same_as": "Bob Smith", "scope": "default"}` |
| `POST` | `/v1/memory/search` | GraphRAG search (RRF + 2-hop + rerank) | `{"query": "Who manages Bob?", "max_hops": 2, "top_k": 10, "scopes": ["default"]}` |
| `GET` | `/v1/memory` | List active facts in the key's scopes, newest first | Query params: `limit` (1–500), `offset` |
| `GET` | `/v1/memory/{id}` | Retrieve memory fact by ID | Path parameter: `id` |
| `PATCH` | `/v1/memory/{id}` | Supersede a fact with a corrected value | `{"new_value": "San Francisco"}` |
| `DELETE` | `/v1/memory/{id}` | Soft revoke / forget a memory fact | Path parameter: `id` |
| `POST` | `/v1/events` | Record episodic conversation event | `{"role": "user", "content": "I like vegetarian meals", "session_id": "s1"}` |
| `GET` | `/healthz` | Health check endpoint | Returns `{"status": "ok", "service": "kryptodb"}` |
| `WebSocket` | `/chat/{thread_id}/stream` | Real-time chat streaming & memory events | Bi-directional streaming with token chunks, `fact_pills`, `committed`, and `pending_approval` |
| `POST` | `/agent/approve` | Approve or reject the write a thread is waiting on (admin keys only) | `{"thread_id": "t1", "approved": true}` |
| `POST` | `/agent/chat` | Send a message without a WebSocket | `{"agent_id": "Agent-1", "message": "Hello", "thread_id": "t1"}` |

### Backward-Compatible Routes

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/api/v1/memory/search` | Aliased to unified GraphRAG search |
| `POST` | `/api/v1/memory/write` | Aliased to `propose_memory` |
| `DELETE` | `/api/v1/memory/revoke/{id}` | Aliased to revoke fact |
| `GET` | `/graph/snapshot` | Visualizer graph snapshot |
| `GET` | `/ontology` | Predicate registry & schema definition |

---

## 🤖 MCP (Model Context Protocol) Integration

KryptoDB provides a first-class FastMCP server for direct tool-use by LLM agents.

### Available MCP Tools

* **`propose_memory(subject, predicate, obj, description=None, scope="default", confidence=1.0, source_event_id=None, quote_substring=None, session_id=None, conversation=None, replaces=None, approved=False)`**
  Stores a fact. Validates the quote against the source event, enforces cardinality (`ONE` vs `MANY`), and resolves conflicts. `replaces` is the id of a fact that is no longer true. Passwords, keys and card numbers are refused; health and ID facts return `approval_required` until `approved` is set. The result can contain a `name_question` for the user.
* **`answer_name_question(...)`**
  Records the user's answer to a `name_question`.
* **`query_memory(query, max_hops=2, top_k=5, requested_scope=None, session_id=None)`**
  Hybrid vector + BM25 search with cycle-safe 2-hop traversal. Returns provenance paths, citation tags, and fact ids.
* **`list_memories(limit=20, offset=0, session_id=None)`**
  Lists active memories in the authorized tenant and scopes, newest first.
* **`correct_memory(id, new_value, session_id=None)`**
  Supersedes an existing fact with a corrected value.
* **`forget_memory(id, session_id=None)`**
  Soft-revokes a fact. Returns `not_found` if no active fact with that id is visible to the key.
* **`record_event(session_id, role, content, scope="default")`**
  Records an episodic conversation turn into the event store.
* **`session_activate(scopes)`** / **`session_show()`**
  Limits the session to the given scopes plus `default`, never beyond the key's own (an empty list removes the limit) / shows the current identity.

### Client Configuration

Neo4j must be running; the daemon need not be. `--directory` matters because `.env` and the API-key database are found relative to the repository. The agent identity, tenant, and scopes come from `KRYPTODB_API_KEY`.

#### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "kryptodb": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/absolute/path/to/KryptoDB",
        "python",
        "-m",
        "kryptodb.interfaces.mcp.server"
      ],
      "env": {
        "KRYPTODB_API_KEY": "<YOUR_API_KEY>",
        "NEO4J_URI": "bolt://localhost:7687",
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": "password"
      }
    }
  }
}
```

#### Cursor / Windsurf / RooCode (`mcp.json`)
```json
{
  "mcpServers": {
    "kryptodb": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/KryptoDB", "python", "-m", "kryptodb.interfaces.mcp.server"],
      "env": {
        "KRYPTODB_API_KEY": "<YOUR_API_KEY>"
      }
    }
  }
}
```

---

## 📂 Target Package Layout

```
kryptodb/
  interfaces/
    mcp/            # FastMCP server & tool definitions (thin adapter)
    http/           # FastAPI routes (/v1, healthz), middleware
  core/
    context.py      # RequestContext (tenant, agent, role, scopes, permissions)
    filters.py      # FilterBuilder: the centralized choke point for all Cypher queries
    observability.py# OpenTelemetry tracer configuration
    ports.py        # Core Protocols: MemoryStore, Retriever, EventStore, Embedder, Reranker
    identity/       # PolicyEngine (RBAC & scope gating), Authenticator (fail-closed SQLite key store)
    memory/         # MemoryService, lifecycle state machine, conflict engine,
                    # predicate registry, EntityResolver, name judge, EntitySummarizer, write policy
    retrieval/      # RetrievalService, hybrid search (RRF), cycle-safe traversal,
                    # ranking pipeline, query parsing, provenance attribution
    episodic/       # Episodic events and conversation summaries
    embeddings/     # Resilient embedder, versioning, failure queue
  infrastructure/
    embeddings/     # LocalSentenceEmbedder (sentence-transformers adapter)
    neo4j/          # Client, schema (indexes), Cypher queries, Neo4jMemoryStore, PlaintextNeo4jRetriever, EncryptedStore/Retrieval
    crypto/         # Experimental encrypted mode: keyring, AES-256-GCM envelope, HMAC blind indexing, RAMVectorIndex
    audit_ledger.py # Tamper-evident SHA-256 append-only hash-chained audit ledger
  workers/          # Plaintext audit scanner (encrypted mode)
  agent_runtime/
    langgraph/      # LangGraph state graph and checkpointer (optional runtime adapter)
  daemon/           # FastAPI application factory (app.py)
tests/
  unit/             # Modular unit tests (security gates, crypto v3, memory lifecycle)
  integration/      # Ingress contract parity, multi-thread scope isolation
  eval/             # 50-query gold benchmark, strict Llama-3.3 evaluation suite
scripts/
  run_eval_benchmark.py   # Benchmark evaluation runner
  eval_ablations.py       # 3-way GraphRAG ablation runner (Flat Vector vs Hybrid RRF 0-hop vs Full 2-Hop + Encrypted parity)
  eval_kryptodb_strict.py # Strict 5-test autonomous evaluation suite
docs/
  ARCHITECTURE.md   # Authoritative system architecture specification
  FILE_CATALOG.md   # Exhaustive file-by-file directory reference
  audit/            # Threat model, benchmarks audit, failure modes, patch plan
  adr/              # Architecture Decision Records (ADR 0001, ADR 0002)
```

---

## 📄 License

Released under the **MIT License**. See `LICENSE` for details.

---

## 👨‍💻 Author & Contributions

Architected and developed with ❤️ by **[Harshit Kandpal](https://github.com/HarK-github)**.  
Feedback, issues, and contributions are welcome! Feel free to open a pull request or submit an issue on GitHub.
