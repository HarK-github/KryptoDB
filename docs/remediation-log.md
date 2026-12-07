# Remediation log

Work from the repository audit, in roadmap order. Steps 1–6 (the core demo path) are done; 7–12 are open.

## Fixed

### Steps 1–2: repository safety and first boot
- Moved `kryptodb.zip` (it contained `.env`) out of the repository. Ignored `*.zip`, `*.tar.gz`, `*.key`.
- `.env.example` boots in plaintext mode without an LLM. The admin key is blank on purpose: the daemon refuses to start until it is set.
- `make start` starts only Neo4j, so it no longer competes with the local daemon for port 8000.
- Tests use temporary key, audit and checkpoint databases instead of the real ones in `data/`.

### Step 3: recall
- Search results are flattened to one fact per graph edge. Previously all hits collapsed into one.
- 1- and 2-hop traversal runs in the daemon; its database client was never set.
- Superseded facts appear only for questions about the past, marked as superseded.
- `GET /v1/memory` lists facts (it always returned none). Wildcard keys search every scope, not just `default`.
- "Forget …" removes a fact only if exactly one matches; otherwise it removes nothing and says why.
- Recalled facts and denials no longer carry over between turns. An unreachable memory is reported as such, not as "nothing stored".
- Without an LLM: statements are parsed with every verb-like predicate in the registry, unparseable ones are kept as notes instead of a `PROCESSED_QUERY` junk fact, and answers state only stored facts.

### Step 4: identity and scopes
- Each agent run carries its caller's credentials in a context variable. They were in `os.environ`, shared by all users. They are never checkpointed.
- `AUTO` reads all of the caller's scopes. `AUTO` writes choose an authorized scope, or ask when the choice is ambiguous.
- A scope the user picks cannot be overridden by the model.
- A write authorized for `default` can no longer be stored in another scope.
- Chat threads are private to the tenant and agent that started them, for sending as well as reading.

### Step 5: approvals and write status
- Sensitive writes produce an approval request over the WebSocket (it was never sent).
- Success is reported only after the memory API confirms. Failures, conflicts and rejections are reported as such, in the API and the UI.
- With several pending facts, rejecting one no longer drops the approved ones.
- Thread events are deduplicated; they were re-appended by the extraction subgraph on each write.
- A lower-confidence conflicting fact is stored as `proposed`; it used to crash on a missing status.

### Step 6: MCP
- The daemon and MCP server share `kryptodb/bootstrap.py`. The standalone MCP server previously had no storage connected.
- Multi-scope keys can use all their scopes over MCP; sessions were stuck on `default`.
- A key revoked in one process stops working in the others without a restart.
- All tools return errors as data. README tool signatures and client configuration corrected.

## Breaking changes
| Area | Change |
|---|---|
| `.env.example` | Default storage mode is plaintext, not encrypted |
| `make start` | Starts Neo4j only |
| `POST /agent/chat` | `user_scope` defaults to `AUTO` (was `research`); `system_events` covers the current turn only; 409 while a write awaits approval |
| `POST /agent/approve` | 409 when nothing is pending; wildcard-scope agent keys can no longer approve, only admins |
| `DELETE /v1/memory/{id}` | 404 for an unknown fact (was 200) |
| `GET /v1/memory` | `limit` must be 1–500 and `offset` ≥ 0 |
| Chat threads | Threads saved before this change have no tenant and open only for admins. Switching agent in the UI starts a new thread |
| Agent status | New value `write_failed` |
| MCP | `forget_memory` can return `not_found`; `session_activate` limits are enforced for admin keys too |

## Changes to existing tests
No assertion was removed or relaxed.
- 12 agent tests expected `written` with no daemon running. They now use the `memory_daemon` stub; one is also seeded with a fact to recall.
- The approve and reject endpoint tests first create a write that is really pending.
- The conflict-routing test uses a real collision (Acme, then Globex) instead of a `PROCESSED_QUERY` placeholder.

## Known limitations
- An approved write is attributed to the admin who approved it, not the requesting agent.
- Encrypted mode: the daemon and MCP server each keep their own in-memory vector index, so one does not see the other's new facts until restart.
- LLM-backed chat was not exercised; tests and live checks used the no-LLM engine.

## Deferred
- **7** UI: reconnect loop, revoking from graph edges, revoked facts still drawn, placeholder node ids on chat events, shared API client, 41 existing ESLint errors.
- **8** Encrypted mode: multi-scope fetch and delete, listing (returns nothing, with a warning), events, forget-user.
- **9** Docker: writable data paths, LLM and storage variables, serving the UI.
- **10** UI lint and build, and a Neo4j service for the live tests, in CI.
- **11** Dead code. **12** README, license, clean-machine quickstart.
- Also: true token streaming (replies are buffered), stale path in `langgraph.json`.
