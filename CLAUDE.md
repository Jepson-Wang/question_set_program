# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**学生学情分析系统** — An AI-powered tutoring backend. Users submit questions or requests; a ReAct agent routes to the appropriate skill (knowledge extraction, variant question generation, general Q&A, or memory retrieval), while a three-tier memory system maintains conversational continuity.

Backend code lives under `backend/`. A React 19 + Vite + TypeScript + Tailwind v4 frontend lives under `frontend/` (see "Frontend" below). It replaced a Vue 3 client that was deleted in `3bd21d6` — check git history if you need to see what that did.

## Running the Server

Run from the **repository root**, not from `backend/`:

```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

The code uses absolute `backend.*` imports, so `cd backend && python -m uvicorn main:app` and `python main.py` both fail with `No module named 'backend'` unless the repo root is on `PYTHONPATH` (PyCharm adds it for you; a plain shell does not). `backend/.env` is loaded by absolute path, so the working directory does not matter for config.

The startup hook (`core/hooks.py`) first checks the Redis version (see "Redis 8.0+" below), then auto-creates all MySQL tables, then migrates any legacy Redis-only short-term memory into MySQL (`migrate_legacy`). It creates tables, not the database: `CREATE DATABASE` is on you.

`docs/` (plans, specs, reviews) is gitignored and kept local only. Never commit anything under it, and do not point code comments at files in it.

## Environment Setup

Copy `backend/.env` and fill in real credentials. Required variables:

```
API_KEY=          # Alibaba DashScope API key
MODEL_NAME=       # Default LLM, e.g. qwen-plus
API_URL=          # https://dashscope.aliyuncs.com/compatible-mode/v1
PLANNER_MODEL=    # Intent routing model
EXTRACT_MODEL=    # Knowledge extraction model
EMBEDDING_MODEL=  # Vector embedding model, e.g. text-embedding-v4
SQL_DATABASE_URL= # mysql+asyncmy://user:pass@host:3306/dbname
REDIS_HOST=
REDIS_PORT=
REDIS_PASSWORD=
REDIS_USERNAME=
```

Optional tuning knobs (all have in-code defaults; a malformed value falls back and logs an error rather than blocking startup):

```
APP_DEBUG=                   # FastAPI debug mode. Default off — leave unset in production
CORS_ALLOW_ORIGINS=          # Comma-separated origins. Default *
PROFILE_PROMOTE_THRESHOLD=   # Times a preference must recur before it enters the profile. Default 2;
                             # below 2 disables frequency confirmation and logs an error at startup
```

Every new environment variable must also be added to `CONFIG_KEYS` in `backend/tests/isolation.py`, or the subprocess tests will silently read the host machine's value instead of the one under test.

Install dependencies: `pip install -r backend/requirements.txt`

## Architecture

### Agent Layer (`backend/agents/`)

Tools and Skills are two different things here; do not mix them up.

**`agents/agent/react_agent.py`** — The active graph, two nodes: `react_think` (function `react_think_node`) and `execute_tool` (function `tool_exec_node`). `react_think_node` calls the LLM, which answers with JSON `{thought, action, action_args, final_result}`; `tool_exec_node` dispatches via `await TOOL_MAP[action]._arun(**args)`. Max 8 ReAct rounds.

Budget, enforced in `tool_exec_node`: each tool may be called at most `DEFAULT_MAX_TOOL_CALLS` (3) times per request, per-tool overrides in `TOOL_MAX_CALLS`. Counts live in `GraphState.tool_call_counts` (initialised in `_build_state`); a blocked call is not executed and returns a `【工具预算】` observation instead. `format_tool_budget()` puts the remaining budget in the system prompt so the model can plan ahead. On the last round a still-pending tool call is turned into a final answer by `_final_answer_from_observations()` — never an empty `final_result`, and never a leak of the internal `【工具预算】`/`【工具执行】` notices (those are instructions to the model, not answers for the user).

**`agents/tools/`** — Executable tools, all LangChain `BaseTool` subclasses and all async (`_arun`). The registry is `TOOLS` / `TOOL_MAP` (keyed by `tool.name`) in `agents/tools/__init__.py`; it is the single dispatch table. Eight tools: `common_tool`, `extract_tool`, `question_set_tool`, `query_memory_tool`, `user_profile_save_tool`, `user_profile_query_tool`, `user_profile_delete_tool`, `load_skill_tool`.

Gotcha: the LLM never supplies identity. `tool_exec_node` injects `user_id` + `session_id` into `query_memory_tool`, and `user_id` into the three `user_profile_*_tool`s, from `GraphState`. It also injects `profile_text` into `question_set_tool`: the generator model never sees the ReAct system prompt, so the profile has to be passed explicitly, and it goes into the generator's **system** message (same reason as above — in the human message "函数=薄弱" reads as "make a function question"). Injected params are kept out of `args_schema`, so the model cannot see or fill them. A new tool that needs any of these must be added to that injection block.

**`agents/skills/`** — Markdown playbooks, not code the graph can call. Each skill is a directory with a `SKILL.md` (frontmatter: `name`, `description`, `triggers`). `loader.py` reads them with an mtime cache, so editing a `SKILL.md` takes effect on the next call without a restart. The agent pulls a playbook into context with `load_skill_tool` (only public Skills whose `loaded_by` is empty; anything else is refused); `match_triggers` does literal substring matching on the user input and adds a hint to the system prompt as a fallback. A `SKILL.md` may carry fenced `skill:<tag>` code blocks that `skill_runner.py` executes (`run_validator`, `load_vocab`) — these files are trusted code, treat edits to them like edits to Python. Optional frontmatter `loaded_by: <tool>` marks a playbook whose body is read only by that tool's inner model (not the main agent): the main agent just picks a Skill name from the list and passes it as the tool's `skill` argument; the tool loads it by name after checking it against `list_skills_loaded_by(<tool>)` (a whitelist — the name is model-supplied, so an unlisted name never reaches `load_skill`), and `load_skill_tool` refuses these. `subjects: [...]` lists the subjects a playbook covers. Current skills: `question_variant_science` / `_chinese` / `_english` / `_humanities` (`loaded_by: question_set_tool`; together they must cover exactly `SCOPE_SUBJECTS`), `profile_schema`, `session_digest` (internal, empty `triggers`). Tool error observations must start with `【工具执行】`, otherwise `_final_answer_from_observations` would hand them to the user as the final answer when rounds run out.

**Initial state** is built in exactly one place, `_build_state` in `api/user_api/agent_api.py`, used by both `/agent/analyse` and the streaming endpoint. Add new `GraphState` keys there; nodes read optional keys with `state.get(...)` because `GraphState` is a `TypedDict` with no runtime checking.

### Memory System (`backend/agents/memory/`)

Three-tier architecture:

| Tier | Storage | Contents | Lifecycle |
|---|---|---|---|
| Short-term | MySQL `memory_record` | Raw `{user_memory, model_memory}` pairs, every turn | Permanent, append-only |
| Digest | MySQL `memory_digest` | A per-session summary of the records outside the cache window | Rebuilt from raw records |
| Long-term | MySQL `user_profile` | Grade, subject, weak_points, preferences, notes | Persistent per user |
| Candidates | Redis HASH `profile:candidates:{user_id}` | `{value, times}` per `field.sub_key` | Per-field sliding TTL: 12h, reset on every submit |

**Short-term memory is MySQL only** (`short_term_memory.py`): every turn is INSERTed into `memory_record`, reads go straight to it (`WHERE user_id=? AND session_id=? ORDER BY id DESC LIMIT n` on the `(user_id, session_id, id)` index). There is deliberately **no Redis cache in front of it**: the read:write ratio is about 1:1 (one read and one write per request), the read is a millisecond index lookup, and a cache would add a second copy to keep consistent for no measurable gain. Do not add one back without load data showing MySQL is the bottleneck; if caching is ever needed, profile and digest (read every request, rarely written) are the candidates, not this. A write or read failure is logged and swallowed — the answer has already been sent. `get_latest_memories` (used by `query_memory_tool`) caps `limit` at `MAX_READ_LIMIT` (10).

**Legacy data**: the old design kept the window only in Redis (`stm:{uid}:{sid}` + `stm:pending:*`) and lost it on TTL expiry. `migrate_legacy()` scans `stm:[0-9]*` and `stm:pending:*` at startup, inserts the entries with their original timestamps, then deletes the old keys. Fingerprints are the same sha1 of the raw entry the old archive used, so re-running it is a no-op. This is the only thing the short-term module still uses Redis for.

**Summary buffer** (`memory_manager.py`): the prompt gets the session digest **plus every raw turn after it** (`get_since(after_id=covered_until_id)`), not the digest plus a fixed last-N. The latest `KEEP_RAW_TURNS` (3) turns are never summarised. After each turn a background task checks whether `DIGEST_EVERY` (5) records have accumulated beyond those 3 (`id_outside_window` is the upper bound); if so `_refresh_digest` rebuilds the summary via `session_digest_agent` — **always over the raw records, never over the previous summary**, so the text cannot drift across successive compressions. So the buffer floats between 3 and 7 turns, and every turn is always either in the digest or in the buffer. A fixed last-3 would leave up to 4 turns in neither. The buffer is capped at `MAX_BUFFER_TURNS` (8), which only bites if digests keep failing. At most one digest task runs per session (`_digesting`); a skipped trigger is picked up by the next turn.

`MemoryManager.get_memory_for_planner()` returns `short_memory`, `long_memory` and `session_digest`. `_build_state` puts the digest plus the summary buffer into `user_input`, and the long-term profile into the **system prompt** (`GraphState.profile_text`, formatted once per request by `format_profile`). The profile is background, not the current request — in `user_input` the model would read "函数=薄弱" as "the user is asking about functions". `weak_points` is rendered with its mastery level; `notes` is never injected and only comes back through `user_profile_query_tool`. A profile written during a request is not visible until the next request. `query_memory_tool` uses `get_latest_memories()` directly.

**Profile writes** (`user_profile_save_tool`, `agents/memory/profile_candidates.py`):

- `grade`, `subject` and `notes` are written straight to MySQL. `weak_points` / `preferences` go through the candidate pool and are only written once the same value has been submitted `PROFILE_PROMOTE_THRESHOLD` times, to tell a stable preference from a one-off request.
- Keys **and values** of `weak_points` / `preferences` are enums defined in the `skill:vocab` block of `agents/skills/profile_schema/SKILL.md`, not in code. Adding a profile dimension means editing that Markdown. Anything outside the vocabulary is stored in `notes` instead of the pool. The counting below is only correct because values are enums (string equality = same claim).
- Counting is one Lua script: same value → `times + 1`; a different value → reset to 1 with the new value. The script reads first and issues exactly **one write, last** — Lua has no rollback, so this is what keeps a mid-script error from leaving half-written state. Keep that shape when changing it. Do not reintroduce a Python-side `HGET` → compute → write.
- Order across stores: write MySQL first, then delete the candidate. The delete is a compare-and-delete (only if the stored value still equals the promoted value). A failure in between means the preference is promoted again later, and the JSON merge is idempotent — duplicate, never lost.
- MySQL side: `update_user_profile` reads with `SELECT ... FOR UPDATE` (JSON columns are rewritten whole, so a plain read loses concurrent updates); first-time creation relies on the `user_id` unique constraint and falls back to an update on conflict.

**Redis 8.0+ is required**: the candidate pool uses `HSETEX`. `ensure_redis_version` runs at startup and refuses to start below 8.0, because an older server would otherwise fail later with a swallowed `unknown command`.

There is **no vector store in the memory layer**. It used to refine memories with an LLM and write them to Chroma; that was replaced because durable facts belong in `user_profile`, per-session volume is small, and Chroma's data was outside `mysqldump`. Chroma remains a dependency for the RAG knowledge base only.

### Chat Sessions (`model/chat.py`, `dao/chat_mapper.py`, `api/user_api/session_api.py`)

`chat_session` / `chat_message` hold the full conversation **for display** (sidebar + history); the memory system above holds what the **model** sees and is trimmed/summarised. They are written independently: the user message is saved before the agent runs, the assistant message after `final_result`, then memory. `session_id` is generated by `POST /sessions`; `/agent/analyse*` takes the user from the token only and 404s on a session the user does not own (404, not 403, so ids cannot be enumerated).

**Per-session serialisation** (`core/session_lock.py`): `/agent/analyse*` runs under a per-`session_id` lock. Two concurrent requests on one session **queue** instead of running in parallel — without it the stored order becomes "completion order" rather than "question order" (one question gets paired with the other's answer) and the two requests' context snapshots trample each other. The lock spans the whole request: write the user message → build state → run the graph → write the assistant message → write memory. Different sessions still run in parallel. The streaming endpoint cannot use `async with` — that would release the lock when the endpoint returns, before a single SSE byte is sent — so it acquires manually and releases in three places: when writing the user message fails, in the generator's `finally`, and in the `finally` of `_SessionStreamingResponse.__call__`. The last one is the real backstop: when the client disconnects, the stream stops at a `yield` and the generator's `finally` does not run until GC. Do not use a `BackgroundTask` for this: Starlette runs it after `stream_response`, so an exception in the stream skips it, and a *sync* background callable runs in a threadpool, where releasing an `asyncio.Lock` cannot wake a waiter blocked in the event loop. `release` is idempotent because more than one of these paths can fire.

Gotcha: `backend/api/__init__.py` binds an `APIRouter` named `user_api`, shadowing the subpackage attribute, so `import backend.api.user_api.agent_api as x` fails. Use `from backend.api.user_api import agent_api`.

### LLM Configuration (`agents/agent/get_llm.py`)

`get_llm(model, streaming)` returns a `ChatOpenAI` instance pointed at the DashScope OpenAI-compatible endpoint. Results are cached by argument via `@singleton_method`. Per-agent model overrides: `PLANNER_MODEL`, `EXTRACT_MODEL`, `DIGEST_MODEL` env vars.

`get_embedding_model()` lives in `agents/agent/embedding.py`, deliberately **not** in `get_llm.py`: importing llama-index costs ~1.5s and 1400+ modules, and nothing on the request path needs embeddings. Only the RAG knowledge base imports it.

### RAG Knowledge Base (`backend/agents/rag/`)

Two stages exist so far: the domain model + stores (stage 1) and the ingest pipeline (stage 2). Retrieval (stage 3) is **not** built yet — there is no retrieval module and no `rag_references` tool; do not assume one exists.

```
backend/agents/rag/
├── config.py            # RagSettings: dirs, thresholds, judge/generator wiring
├── models.py            # QuestionItem / KnowledgeChunk / JudgeResult
├── llm_json.py          # parse_json_object / parse_json_array
├── runtime.py           # RagRuntime: process-wide assembly of the real components
├── store/
│   ├── embedder.py      # Embedder protocol, LlamaIndexEmbedder, dot(), l2_normalize()
│   ├── vector_store.py  # VectorStore protocol + InMemoryVectorStore
│   ├── llama_store.py   # LlamaIndexVectorStore over Chroma (production)
│   └── lexical_index.py # BM25 + knowledge-point inverted index (jieba)
└── ingest/
    ├── loaders.py       # PDF / Word -> list[PageText]
    ├── structurer.py    # sliding-window LLM extraction -> StructureResult
    ├── generator.py     # seed-question generation
    ├── judge.py         # third-party review gate
    ├── dedup.py         # exact + near duplicate removal
    ├── service.py       # IngestService: the single pipeline entry point
    └── __main__.py      # CLI: python -m backend.agents.rag.ingest
```

Invariants to preserve when changing this module:

- **Pipeline order** (`ingest/service.py`): exact dedup → embed → near dedup → judge → write vectors → rebuild the lexical index. Both dedup passes run *before* the judge — a duplicate question is not worth a judge call.
- **The judge must be a different model family** from the generator (`model_family` / `ensure_third_party`): a same-family judge systematically favours its own output.
- **The judge fails closed**: call failure, unparseable output, or a check that is not literally `true` → not passed → quarantine. A gate that is unsure must not let anything through.
- **The judge solves the problem on its own first**, then compares against the given answer. Asking "is this answer right?" invites the model to agree with it.
- **Quarantine lives in MySQL, not in the vector store** — it is workflow state, not retrieval data. `RagQuarantineMapper.set_status` is a conditional update (`WHERE id=? AND status='pending'`), so concurrent reviewers cannot both win.
- **Teaching-material notes skip the judge**: they come from authoritative source text, so only exact dedup applies.
- **The two new tables need explicit registration**: `core/hooks.py` carries `import backend.model.rag`. `Base.metadata.create_all` only knows models that have been imported, and nothing in `main.py`'s import chain pulls in the RAG models.
- **Chroma's local store does not support concurrent writes from multiple processes.** Ingest through the background API while the service runs; after a CLI ingest, restart the service so the lexical index picks up the new questions.
- **RAG skills are `visibility: internal`** (`rag_structuring`, `rag_judge`, `rag_seed_generation`). `list_skills()` excludes them by default, so they never appear in the ReAct agent's skill list — they are ingest prompts, not agent capabilities.

Config (`RagSettings.from_env`): `RAG_DB_DIR`, `RAG_UPLOAD_DIR`, `RAG_EVAL_DIR`, `RERANK_API_URL` / `RERANK_MODEL` / `RERANK_API_KEY`, `JUDGE_API_URL` / `JUDGE_API_KEY` / `JUDGE_MODEL`, `MODEL_NAME` (the generator), `RAG_JUDGE_PASS_SCORE`. Without `JUDGE_*` the ingest gate refuses to run — `build_judge_llm` raises `JudgeConfigError`.

CLI:

```bash
python -m backend.agents.rag.ingest file <file or dir>... [--grade 七年级]
python -m backend.agents.rag.ingest generate --kp 一元一次方程 --grade 七年级 [--difficulty 中等] [-n 10]
```

Exit code 2 means the judge is misconfigured, not that the ingest failed.

## Frontend (`frontend/`)

`npm run dev` (Vite on 5173, proxies `/login`, `/agent`, `/sessions`, `/health` to uvicorn on 8000). Two pages: `/auth` and the chat page at `/` (new conversation) or `/c/:sessionId`.

- **Route prefixes**: SPA routes must not start with a proxied prefix, or a page refresh hits the backend.
- **State**: `store/auth.ts` (token in localStorage), `store/chat.ts` (session list + messages cached per session; a streaming answer always writes back to the session it was sent from).
- **Streaming**: `api/stream.ts` wraps `fetch-event-source` with `openWhenHidden: true` and no retry — both defaults would re-POST the question. Only `thinking` events become margin-note steps.
- **KaTeX**: the top-level `katex` must match the version `rehype-katex` bundles, or the CSS class names differ and sub/superscripts render full size. Font/KaTeX CSS is imported from `main.tsx`, not `@import`ed in `index.css` (Tailwind inlines it and breaks the relative font URLs).
- Visual direction: graph-paper notebook, blue-black ink, red-pen margin notes (`font-hand`, LXGW WenKai). Theme tokens live in `@theme` in `src/index.css`.

## Key Conventions

- All I/O (DB, Redis, LLM calls) is **async throughout**. Keep new code async.
- **Adding a new tool**: create a `BaseTool` subclass with an async `_arun` in `agents/tools/`, and add an instance to `TOOLS` in `agents/tools/__init__.py`. It is then in `TOOL_MAP` automatically.
- **Adding a new Skill**: create `agents/skills/<name>/SKILL.md` with frontmatter. No registration and no restart needed.
- **No read-modify-write against Redis from Python.** The candidate pool does its read + write inside one Lua script; follow that pattern.
- **Blocking calls** go to the dedicated pool in `core/executors.py`, never `run_in_executor(None, ...)`.
- **Tests**: Redis tests use db 15, MySQL lock tests use `TEST_SQL_DATABASE_URL` — it must point at a dedicated test database, never the dev one. Locally a missing service skips; CI sets `REQUIRE_REDIS=1` / `REQUIRE_MYSQL=1` (Redis 8.0, MySQL 8.4) so a missing service fails instead.
- **Memory writes always use the original user text**, not the memory-augmented `user_input`, to prevent context pollution across sessions.
- The old linear planner architecture (`graph_build.py`, `planner_agent.py`, `analyse_agent.py`, `image_gene_agent.py`, `prompt.py`) was deleted in favour of `react_agent.py`. Do not restore it; check git history if you need to see what it did.
