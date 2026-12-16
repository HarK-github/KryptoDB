# Remediation log

Work from the repository audit, in roadmap order. Steps 1–12 are done, except for the items under Deferred.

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

### Security: wildcard keys were treated as admins
- A `writer` key with scope `*` could create admin keys and read other tenants; a `reader` key with scope `*` could write. Admin rights now come only from the `admin` role. `*` means every scope in the key's own tenant.
- The graph snapshot returned names of entities from scopes the key cannot read. It now lists only entities with a visible fact.

**If wildcard keys were issued to anyone, review the list of API keys for admin keys you did not create.**

### Step 7: UI
- One API client (`ui/src/lib/api.ts`) replaces the copies in each component.
- Chat: the reconnect loop is gone, and an invalid key stops retrying (the server now completes the handshake before closing with 4401).
- Graph: facts can be selected by clicking an edge, and revoked facts and entities without facts disappear. Entity names are shown from the first load. The graph clears when access is lost.
- Failed searches, revocations and audit requests are shown instead of looking like empty results.
- New agents can be named on the Agents page; a fresh install had none to choose.
- The MCP configuration no longer contains the browser's own key, which may be the admin key.
- The benchmark figures are labelled as a recorded run. ESLint: 41 errors to 0.

### Step 8: encrypted mode
- Labelled experimental in `.env.example`, the README and a startup warning. The code is unchanged.

### Step 9: Docker
- Separate API and UI images. The old image had no Node to run the UI it contained.
- Key, audit and checkpoint databases are in the `/data` volume; `/app/data` was not writable.
- `data/`, which holds the key database, is no longer copied into the build context.
- `kryptodb-compose.yml` builds and runs the whole stack and passes the LLM settings. Unused variables and secret files are gone.

### Step 10: CI
- New jobs lint and build the UI, and start the container stack. `KRYPTODB_REQUIRE_LIVE_TESTS=1` makes live tests fail rather than skip.
- Dependencies install from `uv.lock`. The evaluation workflow uses Python 3.12.

### Step 11: dead code
- Removed `workers/embedding_retry.py`, two empty packages and the daemon's unused frontend routes. `langgraph.json` points to the real graph.

### Step 12: documentation and packaging
- Added the MIT `LICENSE` the README refers to. README endpoints, request bodies and prerequisites match the code.
- Version is 0.3.0 throughout. Test tools moved from runtime to `dev` dependencies.

### Chat with Gemini
- Every chat message failed with a 500, because Gemini replies with a list of content blocks and the agent expected a string. All model replies now go through `core/message_text.py`.

### Chat context, pronouns and time words
- **Recent chat:** the model now sees the last 5 turns when it analyzes, searches and answers. It used to answer from the latest message alone. Limits: `KRYPTODB_MAX_RECENT_TURNS` and `KRYPTODB_MAX_RECENT_CHARS`.
- **Pronouns:** "She lives in Paris" was stored under an entity named "She". Fact extraction now gets the recent turns, and "forget that she ..." finds the right fact. If it is unclear who is meant, nothing is saved and the reply asks.
- Facts the extractor repeats from earlier turns are dropped, so a replaced or forgotten fact does not come back.
- **Time words** are read from the user's question in code, not left to the model. "What did I tell you yesterday?" returns only facts saved in that range. "Where did Alice live last week?" adds replaced facts instead. Days follow the server's timezone or `KRYPTODB_TIMEZONE`.
- `POST /v1/memory/search` accepts `include_superseded`, `recorded_since` and `recorded_until`. Results carry `valid_from` and `valid_until`.

### Findings of the live end-to-end evaluation
- **Moves:** "Bob moved to Berlin" was stored as `Bob RUNS Berlin`, because one rule covered all state changes. Software changes still become `RUNS` or `USES`; a person's move becomes `LIVES_IN`, which replaces the old home. If the model still mislabels a move of someone with a known home, the code corrects it.
- **Temporary facts:** "Priya is on leave all next week" was dropped during extraction, so questions about it could not be answered. Such facts are now stored with absolute dates (`Priya ON_LEAVE 2026-12-14 to 2026-12-20`).
- The filter for facts copied from earlier turns dropped a new fact if a single word of it, such as "to", had appeared before. All of its words must now have appeared.
- **Replies:** general and creative requests are answered instead of refused. Questions about a period start with what was recorded, without first denying that anything was said. The prompt no longer holds a sentence the model repeated as "I don't have that stored and ask the user".
- The default Gemini model is `gemini-3.5-flash-lite`. A failed extraction call is logged as a warning, not hidden at debug level.
- `scripts/eval_kryptodb_live_e2e.py` runs seven scenarios against the live stack. It paces model requests (`--rpm`) and reads the daemon log (`--daemon-log`) to prove that no rate limit was hit and no fallback was used.
- Replaced facts are explained to the model, which sometimes ignored them when asked about the past.
- **Unclear pronouns** are checked a second time: the model lists who could be meant, and the code accepts the answer only if exactly one name from the conversation fits. This costs one more request, only when a pronoun is unclear.
- **Questions with several parts** are searched with the user's own question as well as the model's keywords, which could leave out the part that finds a fact.
- OpenAI-compatible models retry a refused request up to 6 times (was 2) before the no-LLM fallback.
- Live run before the name handling was added (2026-12-07, `gpt-6-luna`, unpaced, real embeddings): 7 of 7 scenarios passed. The provider refused 67 of 150 requests (limit: 10 per minute), which caused 2 logged fallbacks, so the run does not meet "no rate limits, no fallbacks". The last complete Gemini run, before the pronoun and search fixes, passed 6 of 7 without either.

### Search by meaning
- With `KRYPTODB_USE_REAL_EMBEDDINGS=1`, whole facts are compared with the question by meaning. Before, only entity names were, so "Who's on vacation?" could not find "Priya ON_LEAVE next week".
- Measured through the API with 30 facts and 30 reworded questions: the right fact is found for 29 (was 16) and comes first for 28 (was 14). 8 questions without an answer return 8 unrelated facts in total (was 2).
- The cross-encoder is no longer used. On the same questions it ranked slightly worse than the embedding model, and the 0.20 relevance cutoff would have dropped the right fact for 16 of 30.
- Saving and searching share one model. They had separate ones, with separate settings. If a fact cannot be embedded it is saved without a vector, never with a made-up one.
- `0` now really turns the model off; it was loaded whenever the package was installed.
- `scripts/reembed.py` works. It used hashes instead of the model, and skipped existing vectors.
- `uv sync --extra embeddings` installs the CPU build of PyTorch, without several GB of CUDA packages.

### Names and aliases
- "Kubernetes" and "K8s", or "Bob" and "Bob Smith", used to become separate entities. Now names that differ only in case, articles, hyphens or company endings are the same by rule, and different version numbers never are.
- For similar names the model compares the new sentence with the stored facts and answers same, different or unsure. If it is unsure, the names stay separate and the chat asks ("Is Bob the same as Bob Smith?"). The answer is remembered.
- Full aliases always apply. A first name or nickname is checked once per chat. Names are compared only within one scope, so they cannot leak.
- Each fact keeps the name as it was written, so a wrong merge can be undone. Forgetting an `ALSO_KNOWN_AS` fact separates the names again.
- The extractor is not shown similar names before it writes a fact, as first planned; they are compared right after, before saving.
- Judged by two models on 27 pairs of names: all 27 right. The instructions were adjusted on most of these pairs, so expect less on new ones.

### Replacing facts
- `USES` holds several values: "I use Python", then "I use Docker" keeps both. The model says which stored fact a message makes untrue and must quote the words that say so; otherwise nothing is replaced.
- **A fact could not be saved again** after it was replaced or forgotten (Paris, Berlin, Paris again). Only current facts now hold the unique key; old keys are released at startup.

### Sensitive information
- Passwords, keys and card numbers are never saved, and are removed from recorded events. Health facts and ID numbers wait for approval in any scope.

### Findings from everyday messages
- After "I'm Harsh", later "I ..." facts were dropped by the filter for copied facts and saved as raw sentences. The speaker is now always `User`, and the name is a fact about them.
- Facts were lost at random when the model called "I" or "my flight" unclear. The speaker is never unclear.
- A fact was lost if the model left words out of its quote. The quote is completed from the message; the check for exact quotes is unchanged.
- Passing remarks ("it's so hot today") are small talk and not saved. Likes and dislikes are saved as facts, and free-text notes can be forgotten.
- `POST /agent/chat` ends the reply with what was not saved or removed. The reply is written before saving, so it could claim otherwise.

### Cleanup
- Removed 180 unused imports and variables, and code nothing called: `get_agent_id`, `reconfigure_db`, `activate_scopes`, `deactivate_scopes`, `DeltaExtractionResult`, `supersede_fact`, `parse_query`, `clear_scope`.
- `scripts/eval_kryptodb_strict.py` crashed in its first test because of a second import. The UI passes ESLint.

### Final checks (2026-12-07, `gpt-6-luna`, real embeddings, unpaced)
- 433 automated tests pass, as do the import rules, ESLint, the type check and the UI build.
- 50 everyday messages: 48 handled correctly. This was before the last fixes (completed quotes, likes and dislikes, forgetting notes) and the cleanup; it was not repeated.
- 15 messages on the final code: all facts saved and all small talk skipped. A dentist appointment waited for approval as health information.
- 7 live scenarios on the final code: 6 passed. Scenario 4 hit a request timeout while the machine was out of swap, and passed when repeated alone. The cause of the timeout was not proven. The provider refused 49 of 129 requests, with 1 fallback, so the run does not meet "no rate limits, no fallbacks".
- In a browser, the chat shows the question about a name, accepts the answer and shows the approval card.
### Dependency cleanup (2026-12-16)
- Removed Redis: the client, its compatibility aliases, the old Redis-backed `daemon/auth.py`, and the Redis service in `docker-compose.yml` and CI. Nothing in the app used it; API keys are kept in SQLite.
- Removed the unused Python packages `redis`, `pydantic-settings` and `packaging`, and the npm packages `sigma`, `graphology`, `graphology-layout-forceatlas2`, `graphology-types` and `reconnecting-websocket`.
- Removed two copies of `icon.png`; the UI uses `ui/public/icon.png`.
- Removed the historical `docs/phases`, `docs/audit`, `docs/memory_repair/diagnosis.md` and `docs/MIGRATION_MAP.md`; they remain in git history.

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
| API keys with scope `*` | No longer act as admin: no key management, no other tenants, no acting as another agent, and only the permissions of their role |
| `GET /graph/snapshot` | Omits entities without a visible fact; admins see all tenants unless they name one |
| `POST /v1/memory/propose` | 409 for health and ID facts without `approved: true`; passwords, keys and card numbers are refused. The response can contain `metadata.name_question` |
| `USES` | Holds several values; send `replaces` with the old fact's id to replace one |
| Python API | `EntityResolver` needs a store and a name store; `AliasArbiter`, `find_entity`, `search_entities` and `add_entity` are removed |
| `kryptodb-compose.yml` | `NEO4J_PASSWORD` is required; the admin key comes from `.env`, not a secret file; no Redis; images are built locally |
| `KRYPTODB_USE_REAL_EMBEDDINGS=1` | Run `scripts/reembed.py` once, and again if facts were saved while it was `0` |
| `KRYPTODB_EMBEDDING_MODEL`, `KRYPTODB_EMBEDDING_DIMS` | Removed; they changed the model for saving but not for searching |
| `infrastructure.embeddings` | `EmbeddingService` and `CrossEncoderReranker` removed; `LocalSentenceEmbedder` has no `allow_fallback` |
| Redis | No longer installed or started. `REDIS_URL` is ignored, and `kryptodb.storage` and `kryptodb.infrastructure.redis` are removed |
| `pip install kryptodb` | No longer installs pytest |
| Writing facts (chat, API, MCP) | A pronoun such as "she" or "it" is rejected as subject or object. "IT" in capitals is accepted |
| `KRYPTODB_MAX_RECENT_TURNS` | Counts turns (a user message and its replies), not single messages |
| MCP | `forget_memory` can return `not_found`; `session_activate` limits are enforced for admin keys too |

## Changes to existing tests
No assertion was relaxed. Tests of the removed `AliasArbiter` API were deleted and replaced by tests of the new name handling.
- Two tests expected `USES` to hold one value. One now expects several; in the other the model says which fact is replaced, with the same checks.
- 12 agent tests expected `written` with no daemon running. They now use the `memory_daemon` stub; one is also seeded with a fact to recall.
- The approve and reject endpoint tests first create a write that is really pending.
- The `langgraph.json` test expected the stale path. It now expects the real one and checks that the file exists.
- The conflict-routing test uses a real collision (Acme, then Globex) instead of a `PROCESSED_QUERY` placeholder.

## Known limitations
- Search by meaning compares every fact the caller may read: about 50 ms for 30 facts, 0.4 s for 10,000. The model is English-focused, uses about 0.5 GB of memory and adds about 10 s to startup. Encrypted mode uses the model but was not tested with it.
- Facts saved in encrypted mode cannot be read or searched in plaintext mode.
- An approved write is attributed to the admin who approved it, not the requesting agent.
- Encrypted mode: the daemon and MCP server each keep their own in-memory vector index, so one does not see the other's new facts until restart.
- Questions about a period cover saved facts, not chat transcripts, and list at most `KRYPTODB_RECALL_MAX_FACTS`. Time words are recognized in English only.
- "She" facts saved before the pronoun fix are not repaired.
- Encrypted mode answers 501 to a search by date or for replaced facts.
- LLM-backed chat was checked with `gemini-3.5-flash-lite` and `gpt-6-luna` only.
- `gemini-3.5-flash-lite` called a clear "she" unclear after an earlier unclear "he". The second check was tested on four other models, not yet on this one.
- One chat message makes up to four model requests, five if a pronoun is unclear, plus one for each name that resembles a stored one. The free tier also allows only 500 per day. On Gemini's free tier (15 per minute) a quick conversation hits the limit, which slows replies and can trigger the no-LLM fallback. Automated tests use the no-LLM engine or mocks.

- Without a model, similar names stay separate, and health facts are recognised only by their relation ("is allergic to").
- Two new, similar names saved at the same moment by different processes can stay separate.
- Chat history still contains what the user typed, including passwords.
- `RUNS`, `LEADS` and `DEPLOYED_ON` still hold one value.

## Deferred
- Encrypted mode: multi-scope fetch and delete, listing (returns nothing, with a warning), events, forget-user.
- `daemon/sessions.py` and `core/embeddings/queue.py` are used only by tests.
- True token streaming; replies are buffered.
- Older tests wait about 42 s per connection attempt when Neo4j is down.
- Benchmarks were not re-run.
- `ui/src/app/globals.css` has about 90 class names that no component seems to use. They were left because that file is being redesigned.
