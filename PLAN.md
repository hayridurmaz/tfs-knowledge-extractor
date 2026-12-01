# Handoff / Plan: TFS Knowledge Extractor

Last updated: 2026-12-01. Read this first when resuming on another machine.
Design: [ARCHITECTURE.md](ARCHITECTURE.md). Setup and usage: [README.md](README.md).

---

## 1. Environment facts (from the user, 2026-11-03)

| Topic | Fact |
|---|---|
| Source control / work items | Azure DevOps Server (version unknown), **PAT auth**, 1 collection, 1 project, ~100 **Git** repos, PBIs and Bugs |
| Docs | Confluence on-prem (version unknown), **PAT auth**, 1 space |
| Code | Mostly Java (Spring Boot) and React |
| LLM | DeepSeek "flash" via the company's OpenAI-compatible endpoint, 0.5M context |
| Embeddings (2026-11-04) | Company hosts **`intfloat/multilingual-e5-large`** and **`Qwen3-Embedding-8B`**. Endpoint URL / API shape not yet confirmed |
| Infra | Rancher Kubernetes; Nexus proxy for pip/npm/Docker; any open-source license OK |
| Content language | Mixed (Turkish + English), so multilingual embeddings are needed later |
| Consumers | opencode and Claude Code (MCP) |
| Scope | One team. No per-user permissions. Sending all content to the internal LLM is OK. Nightly batch is enough. Service account available |
| Work items | Many; time-filtered ingestion is acceptable |

## 2. Decisions taken

- **Python 3.12**, tree-sitter parsers, **Neo4j 5.26 Community** (graph + full-text), **MCP server** (`mcp` SDK **2.x**:
  `from mcp.server.mcpserver import MCPServer`; streamable HTTP, stateless).
- Index the **default branch** of each repo only.
- The graph's structure is deterministic (parsers, APIs, regexes). **The LLM is used only for enrichment** (phase 4).
- **Embeddings: use the company-hosted `Qwen3-Embedding-8B`** (proposed, 2026-11-04). It has a 32k-token context (fits whole
  methods and Confluence sections), is strong on multilingual TR+EN and code, and supports Matryoshka truncation, so store
  **1024 dims** (request `dimensions=1024`, or truncate client-side and L2-renormalize) to keep the Neo4j vector index small.
  Queries get an instruction prefix (`Instruct: <task>\nQuery: <q>`); documents get none.
  Fallback: `multilingual-e5-large` (1024 dims, **512-token limit**, needs `query: ` / `passage: ` prefixes, weaker on code).
  Self-hosting `bge-m3` is no longer needed. Neo4j full-text search remains the keyword half of hybrid search.
- Each nightly run rebuilds the desired state in full (cheap thanks to the parse cache keyed by blob SHA), then sweeps
  stale nodes and edges using the `run` stamp.

## 3. Status

### Phase 1: code graph (DONE)

Built and verified on the original machine:
- `pytest`: **25 passed**, including the Neo4j integration tests (sweep, idempotent rerun, impact → frontend route,
  read-only Cypher).
- `kg ingest --local-path tests/fixtures/repos` → Neo4j, then `kg serve`, called by a real MCP client over HTTP
  (all 12 tools listed; `impact` returned endpoint → frontend consumer → route; Cypher writes rejected).
- Synthetic scale run: 60 repos / 12k Java files. Parse: 175 s cold, 6.5 s from cache. Build: 205k nodes,
  739k edges, ~580 MB peak memory. No quadratic hotspot in the profile.

**Verified on the real environment (2026-11-06):**
- Docker image built and published by GitHub Actions to `ghcr.io/hayridurmaz/tfs-knowledge-extractor` (tag `v0.1.0`),
  run with `docker compose` (no local Python).
- Full ingest against the real ADO server succeeded: **467,020 nodes, 1,068,467 edges**, build 44 s (the Neo4j edge
  write is the slow part and logs no progress yet). Fixed on the way: proxy pass-through in compose, and over-long
  range-indexed values ("Property value is too large to index") capped in `store.py`.

**Still open:**
1. **Precision on real code.** Spot-check `CALLS` and `CONSUMES` edges on 2–3 real services. Look at
   `parse_errors` on File nodes and at the `capped over-long indexed value` warnings from the ingest log.
2. **Production host:** decided: docker compose on a Linux VM with a nightly cron (`deploy/nightly.sh`, README
   "Run on a server"). The k8s manifests stay for a later move to Rancher.

### Phase 2: history (BUILT 2026-11-06; running against the real server, current v0.3.4+)

Implemented as designed below, with these choices: hunks are mapped by **re-parsing the file at each commit's blob**
(exact method mapping, through the parse cache) instead of the cheap HEAD-only version; PR→commit uses the PR's
`lastMergeCommit` (no per-PR commits/work-items calls: work item `ArtifactLink`s already give PR/commit→WI links);
PR review threads and work item comments are **not** loaded yet. Code: `src/kg/history.py`, `kg history` CLI,
`Store.write_history`, `Queries.history/work_item`, MCP tools `history` and `work_item`, `tests/test_history.py`.
Production runs on a server with docker compose + cron (`deploy/nightly.sh`), decided 2026-11-06.

Found while running it (2026-11-13..30):
- ~~Work item types are matched by exact name; a localized process returns 0 items silently.~~ Fixed: configured
  names are resolved through `wit/workitemtypes` by name or `referenceName`, so `Bug` also selects a Turkish
  `Hata` (stored as `type: 'Hata', base_type: 'Bug'`, label `:Bug`). Custom types are matched by their own name;
  configured names the project does not have are logged as a warning.
- ~~The `wi_changed` watermark advances from *any* fetched work item.~~ Fixed 2026-11-30: items fetched only because
  a commit/PR/child refers to them no longer move it; only the WIQL result does (`advance_wi_watermark`). A server
  whose watermark already ran ahead needs one `kg history --full-work-items` run.
- Incremental work item window (v0.3.4): WIQL with `timePrecision=true` from the newest `ChangedDate` seen minus
  5 minutes; servers that refuse it fall back to whole days from the day before.
- Pull requests (after v0.3.4): API 5.0 cannot filter by completion time, so PRs created in the last ~60 days are
  still listed, but only those closed since the last run (minus 1 h) are loaded; the log shows both numbers.
- Repo renames/deletions (v0.3.2): mirrors are matched to ADO repos by id, so a renamed repo's folder moves and a
  deleted repo's mirror is removed. The repo include/exclude filter now also applies to parsing and history.
- `0 new commits` on a rerun is expected: commits are incremental per repo, and the mirrors only move when
  `kg ingest` fetches.
- Regexes with `$` in `.env` must be single-quoted (compose interpolation).

Original design:

Goal: `history(id)` and `work_item(id)` MCP tools that answer "which PBIs and bugs touched this method, and why".

Planned design:
- **Commits** (from the local mirrors, no API needed):
  `git log --first-parent <default> --since=<24 months> --format=... -p --unified=0` per repo.
  Map diff hunks (new-file line ranges) to method/function `start_line..end_line` at that commit.
  - Cheap first version: map onto the **current** HEAD line ranges only for files unchanged since the commit, and use
    File-level `MODIFIED` for everything else.
  - Later: re-parse the file at the commit's blob (the cache makes this cheap) for exact method mapping.
  - Nodes: `Commit{sha, message, author, date}`, `Person{name, email}`.
  - Edges: `Commit-MODIFIED{added, deleted}->Method|Function|File`, `Person-AUTHORED->Commit`.
- **Pull requests** (ADO REST):
  - Listing: `GET {project}/_apis/git/repositories/{repoId}/pullrequests?searchCriteria.status=completed&$top=..&$skip=..`
  - Commits: `GET .../pullrequests/{id}/commits`
  - Linked work items: `GET .../pullrequests/{id}/workitems`
  - Threads (review comments; keep non-system ones): `GET .../pullrequests/{id}/threads`
  - Nodes and edges: `PullRequest{id, title, description, status, created, closed, target}`, `PR-CONTAINS->Commit`,
    `PR-RESOLVES->WorkItem`, `ReviewComment` (or fold the comments into a PR property).
- **Work items** (ADO REST):
  - Query with WIQL: `POST {project}/_apis/wit/wiql` with
    `[System.ChangedDate] >= @Today - 730 AND [System.WorkItemType] IN ('Product Backlog Item','Bug','Feature','Epic','Task')`.
  - Then batch-fetch: `GET _apis/wit/workitems?ids=..(≤200)&$expand=relations`.
  - Comments: `GET {project}/_apis/wit/workItems/{id}/comments`. This API is preview on older servers; fall back to
    `System.History` revisions.
  - Fields: title, description, acceptance criteria (`Microsoft.VSTS.Common.AcceptanceCriteria`), repro steps
    (`Microsoft.VSTS.TCM.ReproSteps`), state, area/iteration path, tags, priority/severity. Convert HTML to text.
  - Edges: `WorkItem-CHILD_OF->WorkItem` (from `System.LinkTypes.Hierarchy-Reverse`), and
    `Commit|PR-RESOLVES->WorkItem` from ADO artifact links, `AB#123` / `#123` in messages, and branch names like `feature/123`.
  - Also pull in older work items that are linked from history inside the window.
- **Incrementality**: watermarks in `(:IngestState {id:'history'})`: last commit SHA per repo, max PR id/closed date,
  max work item `ChangedDate`. History facts use `src='history'`, so the code sweep never deletes them. If a
  node's target method disappears, keep a File-level edge.
- **New MCP tools**: `history(id, limit)` returns commits, PRs and work items touching a node, newest first.
  `work_item(id)` returns fields, children/parent, linked PRs/commits and touched methods. Bugs touching a node can be
  a filter on `history`.
- **PAT scopes** needed: Code (Read) and Work Items (Read).
- **Planned code layout**: `src/kg/sources/ado.py` (add PR and WIQL methods), `src/kg/history.py` (git log parsing
  + hunk→method mapping), `src/kg/store.py` (history writer), `src/kg/queries.py` + `mcp_server.py` (tools),
  `tests/test_history.py` (a fixture repo with a few commits made in a temp dir, like `tests/test_sources.py`).

### Phase 3a: Confluence pages + keyword search + exact links (BUILT 2026-11-19, v0.3.0; first real runs 2026-11-30)

Code: `src/kg/sources/confluence.py`, `src/kg/docs.py`, `kg docs [--full|--relink-only]`, `Store.replace_doc_pages /
delete_doc_pages_except / replace_mentions`, `Queries.docs_for/doc_page`, MCP tools `docs_for` and `doc_page`,
`tests/test_docs.py`. Choices: PAT as Bearer (basic auth with `KG_CONFLUENCE_USER` for pre-7.9 servers); pages
paged by `_links.next`; incremental by CQL `lastmodified` minus 1 day; deletions found by a cheap id listing per
run; one `DocSection` per heading with `doc` = text (full-text indexed by the existing `node_text`); MENTIONS
recomputed for all sections every run (cheap, and picks up newly loaded work items/classes); src='docs'.
Not loaded: attachments, comments, blog posts. Needs from the user: Confluence URL, space key, PAT, and the
Confluence version (PATs need Data Center 7.9+).
The first runs against the real server hit read timeouts. Since v0.3.3 a timeout halves the page size (25 → 1) and
re-reads the same offset; connection errors, 429 and 5xx are retried 3 times; the read timeout is
`KG_CONFLUENCE_TIMEOUT` (default 120 s). Still to confirm: a full space loads cleanly and the MENTIONS look right.

### Phase 3b: semantic search (BUILT 2026-11-30, v0.4.0, not yet run against the real endpoint)

Code: `src/kg/embed.py` (texts per kind, `Embedder` client, `run_embed`, `rrf`), `kg embed [--full] [--kinds ..]`,
`Queries.search(mode=hybrid|keyword|semantic)`, `tests/test_embed.py` + an integration test in
`tests/test_neo4j_integration.py` (fake bag-of-words embedder against the real Neo4j vector index). Nightly runs it
after `docs`. Choices:
- Embedded by default: `DocSection, WorkItem, PullRequest, Class` (`KG_EMBED_KINDS`). Method/Function/Commit are
  possible but ~500k methods is a lot of 8B-model calls; better after phase 4 summaries exist (embed the summary).
- Text per kind built from the graph (class: kind + FQN + annotations + javadoc + up to 80 member signatures).
  `embed_hash` = sha1(model, dims, doc prefix, text): reruns only send changed text; changing model/size
  re-embeds all. Vectors stored with `db.create.setNodeVectorProperty` (float32) on `:Embedded`, one cosine index
  `node_embedding_<dims>` (an index for another size is dropped). Kinds removed from `KG_EMBED_KINDS` and nodes
  that became test code are unembedded (`--kinds X` never unembeds the configured others); a node whose text became
  empty or is refused loses its old vector.
- Client: sends `dimensions`; on a 400/422 it retries once without and truncates + L2-normalizes here. 400/413/422
  halve the batch; a single refused text is skipped and counted in `failed`. 408/429/5xx retried 3× with backoff,
  then halved. 401/403/404 (key, URL, model) stop the run at once. Query embeddings: one try, 15 s timeout.
- Prefixes by model name: Qwen3 gets an instruction on queries only; e5 gets `query: `/`passage: ` and 1500 chars.
- `search` (MCP) is hybrid when `KG_EMBED_URL` is set: full-text and vector top-2×limit fused by reciprocal rank
  (k=60), hits marked `via`; the vector query asks for ≥50 neighbours (HNSW recall), 10×limit with filters. Failure at
  query time → keyword only. `embedding`/`embed_hash` are stripped from `get_node`/`cypher` output.
- Neo4j 5.26 quantizes stored vectors (int8, `vector.quantization.enabled` defaults to true): scores are
  approximate (seen in tests as ±0.04 on cosine/2+0.5). Fine for dense real embeddings; if ranking looks noisy on
  the real data, recreate the index with quantization off (4× the memory: ~4 KB per node at 1024 dims).

v0.4.1 (2026-12-01): every step logs progress (percentage, counts, time left; `src/kg/progress.py`): per repo for
fetch/parse/commits, at most every 30 s for Neo4j writes, PRs, work items, Confluence pages and embeddings. Neo4j
"property does not exist" notifications (UNRECOGNIZED, e.g. `heading_path` before any page is loaded) are disabled.

Next steps: set `KG_EMBED_URL`/`KG_EMBED_MODEL` on the server, run `kg embed`, then check a few Turkish and
English questions with `search(mode="semantic")`. That run also answers §4.1 (`dimensions` support: look for the
"refused `dimensions`" warning; rate limits: 429 retries in the log).

Original phase 3 design (the Confluence half is done as 3a):

- Confluence REST: `GET /rest/api/content?spaceKey=..&expand=body.storage,version,ancestors` (paged), incremental
  via CQL `space=X and lastmodified > "<watermark>"`.
- Convert the storage format to markdown, split into sections by heading. Nodes and edges: `ConfluencePage`,
  `Section`, `Page-CHILD_OF->Page`.
- Linking: exact matches against graph names (class names, endpoint paths, repo names, `PBI-123`/work item IDs)
  → `MENTIONS`.
- Embeddings for Section, WorkItem, and Class/Method summaries → Neo4j vector index → hybrid `search`
  (full-text + vector). Add a `docs_for(id)` tool.

### Phase 4: LLM enrichment (DeepSeek flash)

- Bottom-up summaries (class → package → module → repo), stored as `summary` plus `summary_hash` and recomputed only
  when the node's `hash` changes. The upsert uses `SET n += props`, so summaries survive nightly runs.
- Business rules / domain concepts extracted from PBIs, Confluence and code → `Concept`/`BusinessRule` nodes,
  plus fuzzy `DESCRIBES{confidence}` doc↔code links.

### Phase 5: evaluation

- Collect 20–30 real questions from the team and record the expected answers. Score retrieval after every change.

## 4. Open questions for the user

1. ~~Embedding endpoint?~~ e5-large and Qwen3-Embedding-8B, OpenAI-compatible `/v1/embeddings` (2026-11-06).
   Still unknown: whether it honors `dimensions`, and batch/rate limits (the client copes with both; the first
   `kg embed` run will tell). Also needed: the exact base URL, model name and whether it needs an API key.
2. ~~ADO Server version / CA?~~ API 5.0 works against the real server (2026-11-06).
3. ~~Work item types and window?~~ Default type list and the 24-month window are OK; PAT has Work Items (Read).
4. ~~Production host?~~ Docker compose on a server (2026-11-06).

## 5. Resuming on a new machine

```bash
git clone https://github.com/hayridurmaz/tfs-knowledge-extractor.git && cd tfs-knowledge-extractor
py -3.12 -m venv .venv && .venv/Scripts/activate          # Linux/mac: python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                                                     # unit tests pass; Neo4j integration tests are skipped
docker compose up -d neo4j
KG_NEO4J_URI=bolt://localhost:7687 KG_NEO4J_PASSWORD=devpassword pytest   # everything passes (wipes the DB)
```

Notes and gotchas found while building:
- `mcp` is pinned `>=2.3,<3`. The v2 API differs from v1: `MCPServer` replaces `FastMCP`, and client results use
  snake_case (`server_info`, `structured_content`, `is_error`).
- In the neo4j driver, a timeout inside managed transactions needs `@unit_of_work(timeout=..)`. `Query(timeout=..)` only
  works with `session.run`.
- `GET /mcp` opens a never-ending SSE stream, so don't use `curl` on it as a readiness probe (k8s uses a tcpSocket probe).
- `.js` files are parsed with the TSX grammar (React `.js` files contain JSX).
- Bump `PARSER_VERSION` in `src/kg/parsers/__init__.py` whenever parser output changes, or the cache returns stale results.

Suggested first prompt in the new session:
> "Read PLAN.md and ARCHITECTURE.md, verify the test suite passes, then run phase 3b against the real embedding
> endpoint, or start phase 4 (LLM enrichment)."
