"""Phase 3b: embeddings for semantic search.

Texts are built per node kind from the graph itself, sent to an OpenAI-compatible `/embeddings` endpoint, and
stored on the node (`embedding`, plus label :Embedded) behind one Neo4j vector index. `embed_hash` (model, size,
prefix and text) makes reruns incremental: only nodes whose text changed are sent again. Code nodes keep their
embedding across nightly ingests because the upsert uses `SET n += props`.
"""
from __future__ import annotations

import hashlib
import logging
import math
import time

import httpx

from kg.config import Settings
from kg.progress import Progress

log = logging.getLogger(__name__)

QWEN_QUERY_PREFIX = ("Instruct: Given a question about the team's software, retrieve the documentation, work items, "
                     "pull requests and code that answer it\nQuery: ")
PAGE = 500          # nodes read from Neo4j per round trip
RETRIES = 3
QUERY_TIMEOUT = 15  # seconds for a search query's embedding, no retries
RRF_K = 60          # reciprocal rank fusion constant (the usual value from the RRF paper)


def is_e5(model: str) -> bool:
    return "e5" in model.lower()


def prefixes(s: Settings) -> tuple[str, str]:
    """(query prefix, document prefix). e5 needs "query: "/"passage: "; Qwen3 wants an instruction on queries only."""
    e5 = is_e5(s.embed_model)
    q = s.embed_query_prefix if s.embed_query_prefix is not None else ("query: " if e5 else QWEN_QUERY_PREFIX)
    d = s.embed_doc_prefix if s.embed_doc_prefix is not None else ("passage: " if e5 else "")
    return q, d


def max_chars(s: Settings) -> int:
    return s.embed_max_chars or (1500 if is_e5(s.embed_model) else 8000)


def index_name(dims: int) -> str:
    return f"node_embedding_{int(dims)}"


def normalize(vec: list[float], dims: int) -> list[float]:
    """Keep the first `dims` values (Matryoshka truncation) and scale to unit length."""
    v = vec[:dims] if dims else vec
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


# ---------------------------------------------------------------- texts

def _join(*parts) -> str:
    out, seen = [], set()
    for p in parts:
        p = (p or "").strip() if isinstance(p, str) else p
        if p and p not in seen:
            seen.add(p)
            out.append(str(p))
    return "\n".join(out)


def node_text(labels: list[str], p: dict, members: list[str] | None = None, limit: int = 8000) -> str:
    """The text embedded for one node: what a person would read to judge whether it answers a question."""
    if "DocSection" in labels:
        text = _join(p.get("page_title"), p.get("heading_path"), p.get("doc"))
    elif "WorkItem" in labels:
        tags = ", ".join(p.get("tags") or [])
        text = _join(f"{p.get('type') or 'Work item'} {p.get('number')}: {p.get('title') or ''}",
                     f"Area: {p['area']}" if p.get("area") else "", f"Tags: {tags}" if tags else "",
                     p.get("doc"))
    elif "PullRequest" in labels:
        text = _join(f"Pull request {p.get('number')} in {p.get('repo')}: {p.get('title') or ''}", p.get("doc"))
    elif "Commit" in labels:
        text = _join(f"Commit in {p.get('repo')}", p.get("message") or p.get("name"))
    elif "Class" in labels:
        text = _join(f"{p.get('kind') or 'class'} {p.get('fqn') or p.get('name')} ({p.get('repo')})",
                     " ".join(p.get("annotations") or []), p.get("doc"),
                     ("Members: " + "; ".join(members)) if members else "")
    elif "Method" in labels or "Function" in labels:
        sig, owner = p.get("signature") or p.get("name"), p.get("class_fqn")
        text = _join(f"{owner}.{sig}" if owner else sig, f"({p.get('repo')} {p.get('path')})", p.get("doc"),
                     p.get("code"))
    else:
        text = _join(p.get("title") or p.get("name"), p.get("fqn"), p.get("signature"), p.get("url"), p.get("doc"))
    return text[:limit]


def text_hash(s: Settings, text: str) -> str:
    _, doc_prefix = prefixes(s)
    return hashlib.sha1(f"{s.embed_model}|{s.embed_dims}|{doc_prefix}|{text}".encode()).hexdigest()


# ---------------------------------------------------------------- client

class EmbeddingError(RuntimeError):
    def __init__(self, msg: str, client_error: bool = False) -> None:
        super().__init__(msg)
        self.client_error = client_error   # True: this input was refused (4xx); retrying it alone will not help


class Embedder:
    """OpenAI-compatible embeddings client: batching, retries, `dimensions` fallback, unit-length vectors."""

    def __init__(self, s: Settings, http: httpx.Client | None = None, sleep=time.sleep) -> None:
        self.url = f"{s.embed_url}/embeddings"
        self.model, self.dims, self.batch = s.embed_model, s.embed_dims, max(1, s.embed_batch)
        self.query_prefix, self.doc_prefix = prefixes(s)
        self.send_dims = bool(self.dims)
        self.sleep = sleep
        headers = {"Authorization": f"Bearer {s.embed_api_key}"} if s.embed_api_key else {}
        self.http = http or httpx.Client(headers=headers, verify=s.tls_verify,
                                         timeout=httpx.Timeout(s.embed_timeout, connect=30))

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            out += self._call([self.doc_prefix + t for t in texts[i:i + self.batch]])
        return out

    def embed_query(self, text: str) -> list[float]:
        """One quick try: an agent is waiting, and search falls back to keyword on failure."""
        return self._call([self.query_prefix + text], retries=0, timeout=QUERY_TIMEOUT)[0]

    def _call(self, texts: list[str], retries: int = RETRIES, timeout: float | None = None) -> list[list[float]]:
        attempt = 0
        while True:
            body: dict = {"model": self.model, "input": texts}
            if self.send_dims:
                body["dimensions"] = self.dims
            try:
                r = (self.http.post(self.url, json=body, timeout=timeout) if timeout
                     else self.http.post(self.url, json=body))
            except httpx.TransportError as e:
                if attempt < retries:
                    self.sleep(2 ** attempt)
                    attempt += 1
                    continue
                raise EmbeddingError(f"{type(e).__name__} calling {self.url}: {e}") from e
            if r.status_code == 200:
                return self._parse(r, len(texts))
            detail = f"HTTP {r.status_code} from {self.url}: {r.text[:300]}"
            if r.status_code in (400, 413, 422):
                if self.send_dims and r.status_code != 413:
                    # Not every server accepts `dimensions` (vLLM refuses it for non-Matryoshka configs, with a
                    # message that need not say "dimensions"): ask for the full vector and cut it here.
                    # Not counted as an attempt.
                    log.warning("embedding endpoint refused the request with `dimensions` (%s); retrying without, "
                                "vectors are truncated to %d here", detail, self.dims)
                    self.send_dims = False
                    continue
                if len(texts) > 1:   # one oversized input or too big a batch: halve it
                    mid = len(texts) // 2
                    return self._call(texts[:mid], retries, timeout) + self._call(texts[mid:], retries, timeout)
                raise EmbeddingError(detail, client_error=True)
            if r.status_code in (408, 429) or r.status_code >= 500:
                if attempt < retries:
                    self.sleep(2 ** attempt)
                    attempt += 1
                    continue
                if len(texts) > 1:   # a server that keeps failing on a big batch may manage smaller ones
                    mid = len(texts) // 2
                    return self._call(texts[:mid], retries, timeout) + self._call(texts[mid:], retries, timeout)
            # 401/403/404 and the rest: configuration (key, URL, model), not this input; stop the run
            raise EmbeddingError(detail)

    def _parse(self, r: httpx.Response, n: int) -> list[list[float]]:
        data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
        if len(data) != n:
            raise EmbeddingError(f"asked for {n} embeddings, got {len(data)}")
        vecs = [normalize(d["embedding"], self.dims) for d in data]
        if self.dims and any(len(v) != self.dims for v in vecs):
            raise EmbeddingError(f"model returned {len(vecs[0])} dimensions, KG_EMBED_DIMS={self.dims}")
        return vecs


# ---------------------------------------------------------------- search fusion

def rrf(*ranked: list[dict], limit: int = 20) -> list[dict]:
    """Reciprocal rank fusion of result lists (each item has an `id`); keeps the first copy of each item and
    records which lists found it in `via`."""
    scores: dict[str, float] = {}
    items: dict[str, dict] = {}
    for name, hits in zip(("keyword", "semantic"), ranked):
        for rank, h in enumerate(hits):
            scores[h["id"]] = scores.get(h["id"], 0.0) + 1.0 / (RRF_K + rank + 1)
            item = items.setdefault(h["id"], {**h, "via": []})
            item["via"].append(name)
    out = sorted(items.values(), key=lambda x: -scores[x["id"]])[:limit]
    for x in out:
        x["score"] = round(scores[x["id"]] * 100, 3)
    return out


# ---------------------------------------------------------------- orchestration

def ensure_index(st, dims: int) -> str:
    """One vector index over :Embedded(embedding). A different size needs a different index; old ones are dropped
    (Neo4j allows one vector index per label and property)."""
    name = index_name(dims)
    for r in st.run("SHOW VECTOR INDEXES YIELD name WHERE name STARTS WITH 'node_embedding_' RETURN name"):
        if r["name"] != name:
            log.info("dropping vector index %s (KG_EMBED_DIMS is now %d)", r["name"], dims)
            st.run(f"DROP INDEX {r['name']} IF EXISTS")
    st.run(f"CREATE VECTOR INDEX {name} IF NOT EXISTS FOR (n:Embedded) ON (n.embedding) "
           f"OPTIONS {{indexConfig: {{`vector.dimensions`: {int(dims)}, `vector.similarity_function`: 'cosine'}}}}")
    st.run("CALL db.awaitIndexes(300)")
    return name


def _read_page(st, kind: str, after: str) -> list:
    members = ("COLLECT { MATCH (n)-[:CONTAINS]->(m:Method) WHERE NOT m:Test "
               "RETURN coalesce(m.signature, m.name) ORDER BY m.start_line, m.id LIMIT 80 }"
               if kind == "Class" else "[]")
    return st.run(
        f"MATCH (n:Node:{kind}) USING INDEX n:Node(id) WHERE n.id > $after AND NOT n:Test "
        "RETURN n.id AS id, labels(n) AS labels, n.embed_hash AS h, "
        "n {.name, .title, .fqn, .kind, .repo, .path, .type, .number, .area, .tags, .doc, .message, .signature, "
        "   .class_fqn, .code, .url, .annotations, .page_title, .heading_path} AS p, "
        f"{members} AS members ORDER BY n.id LIMIT $page", after=after, page=PAGE)


def _write(st, rows: list[dict]) -> None:
    st.run("UNWIND $rows AS r MATCH (n:Node {id: r.id}) "
           "CALL db.create.setNodeVectorProperty(n, 'embedding', r.v) "
           "SET n.embed_hash = r.h, n:Embedded", rows=rows)


def _unembed(st, ids: list[str]) -> None:
    """Drop a stale vector (text now empty, or refused): better no hit than a hit for text that is gone."""
    if ids:
        st.run("UNWIND $ids AS id MATCH (n:Embedded {id: id}) REMOVE n:Embedded, n.embedding, n.embed_hash", ids=ids)


def run_embed(s: Settings, full: bool = False, kinds: list[str] | None = None, embedder: Embedder | None = None,
              store=None) -> dict:
    """Embed nodes of `kinds` (default KG_EMBED_KINDS) whose text changed. Afterwards, nodes outside
    KG_EMBED_KINDS (plus `kinds`) and test code lose their vectors, so `--kinds X` never unembeds the others."""
    from kg.store import Store, _label

    if s.embed_dims <= 0:
        raise ValueError("KG_EMBED_DIMS must be a positive vector size (the index needs it)")
    t0 = time.time()
    kinds = [_label(k) for k in (kinds or s.embed_kinds)]
    keep = sorted(set(kinds) | set(s.embed_kinds))
    emb = embedder or Embedder(s)
    st = store or Store(s)
    limit = max_chars(s)
    stats = {"kinds": kinds, "model": s.embed_model, "dims": s.embed_dims, "seen": 0, "embedded": 0,
             "unchanged": 0, "empty": 0, "failed": 0, "removed": 0}

    def flush(todo: list[tuple[str, str, str]]) -> None:
        try:
            ok = list(zip(todo, emb.embed_documents([t for _, t, _ in todo])))
        except EmbeddingError as e:
            if not e.client_error:
                raise
            ok, bad = [], []   # the batch held an input the server refuses: one by one, skip the bad ones
            for item in todo:
                try:
                    ok.append((item, emb.embed_documents([item[1]])[0]))
                except EmbeddingError as e1:
                    if not e1.client_error:
                        raise
                    bad.append(item[0])
                    log.warning("embedding refused for %s: %s", item[0], e1)
            stats["failed"] += len(bad)
            _unembed(st, bad)
        _write(st, [{"id": nid, "h": h, "v": v} for (nid, _, h), v in ok])
        stats["embedded"] += len(ok)

    try:
        stats["index"] = ensure_index(st, s.embed_dims)
        for kind in kinds:
            after, todo, empty = "", [], []
            total = st.run(f"MATCH (n:Node:{kind}) WHERE NOT n:Test RETURN count(n) AS c")[0]["c"]
            prog = Progress(log, f"embed {kind}", total)
            base = dict(stats)

            def done() -> str:
                return (f"{stats['embedded'] - base['embedded']:,} embedded, "
                        f"{stats['unchanged'] - base['unchanged']:,} unchanged")
            while True:
                rows = _read_page(st, kind, after)
                if not rows:
                    break
                after = rows[-1]["id"]
                for r in rows:
                    stats["seen"] += 1
                    prog.add(extra=done())
                    text = node_text(r["labels"], r["p"], r["members"], limit)
                    if not text.strip():
                        stats["empty"] += 1
                        if r["h"]:
                            empty.append(r["id"])
                        continue
                    h = text_hash(s, text)
                    if not full and r["h"] == h:
                        stats["unchanged"] += 1
                        continue
                    todo.append((r["id"], text, h))
                    if len(todo) >= emb.batch:
                        flush(todo)
                        todo = []
                _unembed(st, empty)
                empty = []
            if todo:
                flush(todo)
            log.info("%s", prog.line(done()))
        # kinds no longer configured, and nodes that became test code, leave the index
        stats["removed"] = st._sweep(
            "MATCH (n:Embedded) WHERE n:Test OR none(l IN labels(n) WHERE l IN $keep) WITH n LIMIT 5000 "
            "REMOVE n:Embedded, n.embedding, n.embed_hash RETURN count(*) AS c", keep=keep)
    finally:
        if store is None:
            st.close()
    stats["seconds"] = round(time.time() - t0, 1)
    log.info("embed finished: %s", stats)
    return stats
