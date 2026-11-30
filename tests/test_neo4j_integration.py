"""Loads the fixture graph into a real Neo4j and exercises the MCP query layer.

Needs a running Neo4j: `docker compose up -d neo4j` and KG_NEO4J_URI/KG_NEO4J_PASSWORD set.
WARNING: wipes the target database.
"""
import os

import pytest

from kg.config import Settings

pytestmark = pytest.mark.neo4j

if not os.environ.get("KG_NEO4J_URI"):
    pytest.skip("KG_NEO4J_URI not set (integration test needs Neo4j)", allow_module_level=True)


@pytest.fixture(scope="module")
def q(graph):
    from kg.queries import Queries
    from kg.store import Store

    s = Settings()
    st = Store(s)
    st.run("MATCH (n) DETACH DELETE n")
    st.init_schema()
    # write a stale node first to prove the sweep removes it
    st.run("CREATE (:Node:Class {id: 'java:order-service:old.Gone', repo: 'order-service', src: 'code', run: 'old'})")
    stats = st.write_graph(graph, "run-1", sorted({n.props["repo"] for n in graph.nodes.values()
                                                   if n.label == "Repository"}), full=True)
    assert stats["deleted_nodes"] == 1
    # idempotent: a second run with the same graph neither duplicates nor deletes
    stats2 = st.write_graph(graph, "run-2", ["common-lib", "customer-service", "order-service", "web-app"], full=True)
    assert stats2["deleted_nodes"] == 0 and stats2["deleted_edges"] == 0
    assert st.run("MATCH (n:Node) RETURN count(n) AS c")[0]["c"] == len(graph.nodes)
    assert st.run("MATCH ()-[r]->() RETURN count(r) AS c")[0]["c"] == len(graph.edges)
    yield Queries(st.driver, s.neo4j_database)
    st.close()


O = "java:order-service:com.acme.order"


def test_search_and_find(q):
    hits = q.search("order service", kinds=["Class"])
    assert hits[0]["id"] in (f"{O}.service.OrderService", f"{O}.service.OrderServiceImpl")
    assert q.search("Customer not found", search_code=True)[0]["id"] == f"{O}.service.OrderServiceImpl#place(Order)"
    assert [x["id"] for x in q.find_symbol("OrderController")] == [f"{O}.api.OrderController"]
    assert q.find_symbol("api.OrderController")[0]["id"] == f"{O}.api.OrderController"  # FQN suffix


def test_get_node(q):
    n = q.get_node(f"{O}.api.OrderController")
    assert "@RestController" in n["annotations"]
    assert any(m["name"] == "get" for m in n["members"])
    assert n["relationships"]["->INJECTS"] == 1
    m = q.get_node(f"{O}.service.OrderServiceImpl#place(Order)")
    assert "customerClient.exists" in m["code"]


def test_callers_through_interface(q):
    callers = q.callers(f"{O}.service.OrderServiceImpl#place(Order)")
    c = next(x for x in callers if x["id"] == f"{O}.api.OrderController#create(Order)")
    assert c["via_interface"] is True


def test_callees_include_implementations(q):
    ids = {x["id"]: x["rel"] for x in q.callees(f"{O}.api.OrderController#create(Order)", depth=1)}
    assert ids[f"{O}.service.OrderService#place(Order)"] == "CALLS"
    assert ids[f"{O}.service.OrderServiceImpl#place(Order)"] == "IMPLEMENTATION"


def test_impact_reaches_frontend_route(q):
    imp = q.impact(f"{O}.service.OrderServiceImpl#find(Long)")
    assert "ep:order-service:GET:/api/orders/{id}" in {e["id"] for e in imp["endpoints"]}
    assert "ts:web-app:src/api/client.ts#getOrder" in {c["id"] for c in imp["endpoint_consumers"]}
    users = {c["id"] for c in imp["consumer_callers"]}
    assert "ts:web-app:src/pages/OrderPage.tsx#OrderPage" in users
    assert "route:web-app:/orders/:id" in {r["id"] for r in imp["routes"]}


def test_endpoints_and_repos(q):
    eps = q.endpoints(path="/customers/:id/exists")
    assert eps[0]["consumers"][0]["id"] == f"{O}.client.CustomerClient#exists(Long)"
    repos = {r["name"]: r for r in q.list_repos()}
    assert repos["order-service"]["depends_on_repos"] == ["common-lib"]
    ov = q.repo_overview("order-service")
    assert ov["http_calls_to_repos"] == [{"repo": "customer-service", "calls": 1}]
    assert ov["http_calls_from_repos"] == [{"repo": "web-app", "calls": 3}]


def test_cypher_is_read_only(q):
    assert q.cypher("MATCH (r:Repository) RETURN r.name AS n ORDER BY n")[0] == {"n": "common-lib"}
    with pytest.raises(Exception):
        q.cypher("CREATE (:Hacked)")


def test_mcp_tools_registered():
    from kg.mcp_server import create_server
    import anyio

    server = create_server(Settings())
    names = {t.name for t in anyio.run(server.list_tools)}
    assert {"search", "find_symbol", "get_node", "callers", "callees", "impact", "endpoints", "cypher",
            "history", "work_item", "docs_for", "doc_page"} <= names


def test_oversized_indexed_values_are_written(q):
    """A huge string literal used as URL/topic must not fail the load (range index key limit ~8 KB)."""
    from kg.graph import Graph
    from kg.store import Store

    huge = "/api/" + "x" * 20000
    g = Graph()
    g.node("repo:huge-repo", "Repository", name="huge-repo", repo="huge-repo")
    g.node(f"topic:{huge}", "Topic", name=huge, repo="huge-repo")
    g.node("api:huge-repo:A.java:1", "ApiCall", name=f"GET {huge}", url=huge, repo="huge-repo", path="A.java")
    g.edge("PUBLISHES", "api:huge-repo:A.java:1", f"topic:{huge}")
    st = Store(Settings())
    try:
        st.write_graph(g, "run-huge", ["huge-repo"], full=False)
        st.write_graph(g, "run-huge-2", ["huge-repo"], full=False)  # rerun merges onto the same nodes
        rows = st.run("MATCH (a:ApiCall {repo: 'huge-repo'})-[:PUBLISHES]->(t:Topic) RETURN a.url AS url")
        assert len(rows) == 1 and rows[0]["url"] == huge
    finally:
        st.run("MATCH (n:Node {repo: 'huge-repo'}) DETACH DELETE n")
        st.close()


def test_history_written_and_queried(q, tmp_path):
    """Commits from a real git repo + a work item, linked onto the fixture code graph."""
    from conftest import FIND, PLACE, make_history_repo

    from kg.history import HistoryGraph, commit_id, commits_with_spans
    from kg.pipeline import ParseCache
    from kg.store import Store

    mirror, shas = make_history_repo(tmp_path)
    h = HistoryGraph()
    commits_with_spans(mirror, ParseCache(None), h, since=None, exclude=None)
    h.add_pull_request("order-service", {"pullRequestId": 77, "title": "Better error in find",
                                         "sourceRefName": "refs/heads/feature/5555-find",
                                         "creationDate": "2025-03-01T10:00:00Z",
                                         "lastMergeCommit": {"commitId": shas["merge"]}})
    for n, typ, title in ((4321, "Bug", "Total is wrong"), (5555, "Product Backlog Item", "Clear errors")):
        h.add_work_item({"id": n, "fields": {"System.WorkItemType": typ, "System.Title": title}}, {})
    st = Store(Settings())
    try:
        st.write_history(h.g)
        st.write_history(h.g)  # idempotent
        assert st.run("MATCH (c:Commit) RETURN count(c) AS c")[0]["c"] == 4

        hist = q.history(PLACE)
        assert hist[0]["sha"] == shas["c2"]
        assert hist[0]["work_items"][0]["id"] == "wi:4321" and hist[0]["work_items"][0]["via"] == "message"
        f = q.history(FIND)
        assert f[0]["sha"] == shas["merge"] and f[0]["pull_requests"][0]["number"] == 77
        assert f[0]["work_items"][0] == {"id": "wi:5555", "number": 5555, "type": "Product Backlog Item",
                                         "base_type": "Product Backlog Item", "title": "Clear errors", "state": None, "via": "pr-branch",
                                         "confidence": 0.6}
        assert [x["sha"] for x in q.history(PLACE, work_item_types=["Bug"])] == [shas["c2"]]
        assert q.history(FIND, work_item_types=["Bug"]) == []
        # a class aggregates its methods' history
        cls = q.history("java:order-service:com.acme.order.service.OrderServiceImpl")
        assert {shas["c2"], shas["merge"]} <= {x["sha"] for x in cls}
        assert q.history("repo:order-service")[0]["sha"] == shas["c4"]

        wi = q.work_item("AB#5555")
        assert wi["title"] == "Clear errors" and wi["pull_requests"][0]["number"] == 77
        assert wi["commits"][0]["id"] == commit_id("order-service", shas["merge"])
        assert FIND in {t["id"] for t in wi["touched_code"]}
        assert "error" in q.work_item("999999")
        # work items are found by full-text search
        assert q.search("Total is wrong", kinds=["WorkItem"])[0]["id"] == "wi:4321"
    finally:
        st.run("MATCH (n:Node {src: 'history'}) DETACH DELETE n")
        st.close()


def test_docs_written_linked_and_queried(q):
    """Confluence pages -> sections -> MENTIONS onto the fixture code graph; page update replaces sections."""
    from kg.docs import DocsGraph, relink
    from kg.store import Store

    ctrl = f"{O}.api.OrderController"

    def page(version, body):
        return {"id": "900", "title": "Order API", "space": {"key": "TEAM"}, "version": {"number": version},
                "ancestors": [{"id": "1", "title": "Home"}], "_links": {"webui": "/display/TEAM/Order+API"},
                "body": {"storage": {"value": body}}}

    st = Store(Settings())
    try:
        home = DocsGraph("https://wiki.local")
        home.add_page({"id": "1", "title": "Home", "space": {"key": "TEAM"},
                       "body": {"storage": {"value": "<p>x</p>"}}})
        st.replace_doc_pages(home.g, home.pages)
        dg = DocsGraph("https://wiki.local")
        dg.add_page(page(1, "<p>Overview of order-service.</p><h1>Get order</h1>"
                            "<p>OrderController serves GET /api/orders/{id}.</p><h1>Old</h1><p>gone soon</p>"))
        st.replace_doc_pages(dg.g, dg.pages)
        assert relink(st)["mentions"] == 3
        assert st.run("MATCH (:ConfluencePage {id:'conf:900'})-[:CHILD_OF]->(:ConfluencePage {id:'conf:1'}) "
                      "RETURN count(*) AS c")[0]["c"] == 1

        docs = q.docs_for(ctrl)
        assert docs[0]["section"] == "conf:900#s1" and docs[0]["heading"] == "Get order"
        assert docs[0]["confidence"] == 0.8 and docs[0]["url"].endswith("#OrderAPI-Getorder")
        # a method of the controller finds the section through its class (lower confidence)
        get_m = next(m["id"] for m in q.get_node(ctrl)["members"] if m["name"] == "get")
        assert q.docs_for(get_m)[0]["confidence"] == 0.64
        assert q.docs_for("ep:order-service:GET:/api/orders/{id}")[0]["section"] == "conf:900#s1"
        assert q.docs_for("repo:order-service")[0]["section"] == "conf:900#s0"
        assert q.search("gone soon", kinds=["DocSection"])[0]["id"] == "conf:900#s2"

        p = q.doc_page("Order API")
        assert [s["heading"] for s in p["sections"]] == ["Order API", "Get order", "Old"]
        assert p["parent"] == [{"id": "conf:1", "title": "Home"}]
        assert {m["id"] for m in p["mentions"]} == {ctrl, "repo:order-service", "ep:order-service:GET:/api/orders/{id}"}
        assert q.doc_page("900")["title"] == "Order API" and "error" in q.doc_page("nope")

        # new version without the "Old" heading: its section and its mentions disappear
        dg2 = DocsGraph("https://wiki.local")
        dg2.add_page(page(2, "<h1>Get order</h1><p>OrderController only.</p>"))
        st.replace_doc_pages(dg2.g, dg2.pages)
        relink(st)
        secs = st.run("MATCH (:ConfluencePage {id:'conf:900'})-[:HAS_SECTION]->(s) RETURN s.name AS h")
        assert [r["h"] for r in secs] == ["Get order"]   # no intro text this time, so only one section
        assert q.docs_for("repo:order-service") == []
        assert q.docs_for(ctrl)[0]["excerpt"] == "OrderController only."
        # a page removed from the space is deleted with its sections
        assert st.delete_doc_pages_except("TEAM", {"conf:1"}) == 1
        assert st.run("MATCH (n:Node) WHERE n.id STARTS WITH 'conf:900' RETURN count(n) AS c")[0]["c"] == 0
    finally:
        st.run("MATCH (n:Node {src: 'docs'}) DETACH DELETE n")
        st.close()


class FakeEmbedder:
    """Bag of words: the test's query words get their own dimensions, every other word is hashed into the rest.
    (Hashing everything let a short class text share a bucket with a query word and outrank the right one.)"""
    batch = 8
    dims = 256
    RESERVED = {"refunds": 0, "chargebacks": 1}

    @classmethod
    def vec(cls, text):
        import hashlib
        import math
        import re

        v = [0.0] * cls.dims
        for w in re.findall(r"[a-z0-9]+", text.lower()):
            i = cls.RESERVED.get(w)
            if i is None:
                i = len(cls.RESERVED) + int(hashlib.md5(w.encode()).hexdigest(), 16) % (cls.dims - len(cls.RESERVED))
            v[i] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed_documents(self, texts):
        return [self.vec(t) for t in texts]

    def embed_query(self, text):
        return self.vec(text)


class BrokenEmbedder(FakeEmbedder):
    def embed_query(self, text):
        raise ConnectionError("embedding service down")


def test_embeddings_and_semantic_search(q, graph):
    from kg.embed import index_name, run_embed
    from kg.queries import Queries
    from kg.store import Store

    s = Settings(embed_url="http://fake", embed_dims=FakeEmbedder.dims, embed_kinds=["Class"])
    st, fake, ctrl = Store(s), FakeEmbedder(), f"{O}.api.OrderController"
    old_doc = st.run("MATCH (c:Class {id: $id}) RETURN c.doc AS d", id=ctrl)[0]["d"]
    try:
        classes = st.run("MATCH (c:Class) WHERE NOT c:Test RETURN count(c) AS c")[0]["c"]
        stats = run_embed(s, embedder=fake, store=st)
        assert stats["embedded"] == classes > 0 and stats["failed"] == 0
        assert st.run("MATCH (n:Embedded) RETURN count(n) AS c")[0]["c"] == classes
        # incremental: nothing changed, nothing sent
        again = run_embed(s, embedder=fake, store=st)
        assert again["embedded"] == 0 and again["unchanged"] == classes
        # a nightly code re-ingest (SET n += props, optional labels reset) keeps vectors and hashes
        st.write_graph(graph, "run-embed", ["common-lib", "customer-service", "order-service", "web-app"], full=True)
        assert st.run("MATCH (n:Embedded) WHERE n.embedding IS NOT NULL RETURN count(n) AS c")[0]["c"] == classes
        assert run_embed(s, embedder=fake, store=st)["embedded"] == 0
        # embedding one kind on request leaves the configured others alone
        assert run_embed(s, kinds=["DocSection"], embedder=fake, store=st)["removed"] == 0
        assert st.run("MATCH (n:Embedded) RETURN count(n) AS c")[0]["c"] == classes
        # one changed text, one re-embedded
        # a strong signal: Neo4j quantizes stored vectors (int8), which blurs weak bag-of-words similarities
        st.run("MATCH (c:Class {id: $id}) SET c.doc = $d", id=ctrl,
               d="Handles customer refunds and chargebacks. " + "Refunds chargebacks. " * 20)
        assert run_embed(s, embedder=fake, store=st)["embedded"] == 1

        sq = Queries(st.driver, s.neo4j_database, fake, index_name(FakeEmbedder.dims))
        sem = sq.search("refunds chargebacks", mode="semantic", limit=3)
        assert sem[0]["id"] == ctrl, [(x["id"], x["score"]) for x in sem]
        hybrid = sq.search("refunds", limit=5)
        assert hybrid[0]["id"] == ctrl and hybrid[0]["via"] == ["keyword", "semantic"]
        assert sq.search("refunds", kinds=["Method"], mode="semantic") == []   # methods are not embedded
        # the vector never reaches an agent
        assert "embedding" not in q.get_node(ctrl) and "embed_hash" not in q.get_node(ctrl)
        # embedding service down: keyword results, no error
        broken = Queries(st.driver, s.neo4j_database, BrokenEmbedder(), index_name(FakeEmbedder.dims))
        assert broken.search("refunds")[0]["id"] == ctrl
        # a kind dropped from KG_EMBED_KINDS leaves the index
        pruned = run_embed(Settings(embed_url="http://fake", embed_dims=FakeEmbedder.dims,
                                    embed_kinds=["DocSection"]), embedder=fake, store=st)
        assert pruned["removed"] == classes
        assert st.run("MATCH (n:Embedded) RETURN count(n) AS c")[0]["c"] == 0
    finally:
        st.run("MATCH (c:Class {id: $id}) SET c.doc = $d", id=ctrl, d=old_doc)
        st.run("MATCH (n:Embedded) REMOVE n:Embedded, n.embedding, n.embed_hash")
        st.close()
