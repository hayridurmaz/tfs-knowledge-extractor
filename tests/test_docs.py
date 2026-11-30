import json

import httpx

from kg.config import Settings
from kg.docs import DocsGraph, Lookup, _cql_since, anchor, find_mentions, storage_to_sections
from kg.sources.confluence import ConfluenceClient, describe_error

STORAGE = (
    "<p>Intro for OrderService in order-service.</p>"
    "<h1>API</h1><p>Call <code>GET /api/orders/{id}</code>, see "
    '<a href="https://tfs.local/tfs/Coll/Proj/_workitems/edit/4321">the bug</a>.</p>'
    "<h2>Details</h2><ul><li>one</li><li>two</li></ul>"
    '<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">java</ac:parameter>'
    "<ac:plain-text-body><![CDATA[if (a < b) { x(); }]]></ac:plain-text-body></ac:structured-macro>"
    "<h1>  </h1>"
    '<h1>Links</h1><p><ac:link><ri:page ri:content-title="Other Page"/>'
    "<ac:plain-text-link-body><![CDATA[shown text]]></ac:plain-text-link-body></ac:link> and PBI 5555</p>"
    "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
)


def test_storage_to_sections():
    secs = storage_to_sections("Order Guide", STORAGE)
    assert [(s.heading, s.level, s.path) for s in secs] == [
        ("Order Guide", 0, []), ("API", 1, ["API"]), ("Details", 2, ["API", "Details"]), ("Links", 1, ["Links"])]
    intro, api, details, links = secs
    assert intro.text == "Intro for OrderService in order-service."
    assert "GET /api/orders/{id}" in api.text
    assert api.links == ["https://tfs.local/tfs/Coll/Proj/_workitems/edit/4321"]
    assert "- one\n- two" in details.text
    assert "```\nif (a < b) { x(); }\n```" in details.text   # CDATA kept, macro parameter ("java") dropped
    assert "java" not in details.text
    assert "Other Page and PBI 5555" in links.text and "shown text" not in links.text
    assert "| A | B" in links.text and "| 1 | 2" in links.text
    assert storage_to_sections("Empty", "") == []


def test_find_mentions():
    lk = Lookup(work_items={4321, 5555}, prs={77}, repos={"order-service": "repo:order-service", "api": "repo:api"},
                classes={"OrderService": ["java:o:OrderService"], "Util": ["a", "b"],
                         "BaseEntity": ["e1", "e2", "e3", "e4"]},
                fqns={"com.acme.order.OrderService": "java:o:OrderService"},
                endpoints={"/api/orders/{}": ["ep:order-service:GET:/api/orders/{id}"]})
    text = ("OrderService (com.acme.order.OrderService) in order-service calls GET /api/orders/{orderId}. "
            "Fixes AB#4321, see PBI 5555 and PR 77. Not: &#8217; #12 #999 /api BaseEntity api")
    m = find_mentions(text, ["https://tfs/_git/x/pullrequest/77"], lk)
    assert m == {
        "java:o:OrderService": ("class", 1.0),          # FQN beats the simple-name match
        "repo:order-service": ("repo", 0.9),
        "ep:order-service:GET:/api/orders/{id}": ("endpoint", 0.8),
        "wi:4321": ("work_item", 0.8),
        "wi:5555": ("work_item", 0.8),
        "pr:77": ("pull_request", 1.0),                 # the URL beats "PR 77"
    }  # short repo names, unknown numbers and names shared by > 3 classes are ignored


def test_docs_graph_page():
    dg = DocsGraph("https://wiki.local/")
    dg.add_page({"id": "123", "title": "Order Guide", "space": {"key": "TEAM"},
                 "version": {"number": 7, "when": "2026-11-01T10:00:00.000+03:00", "by": {"displayName": "Ayşe"}},
                 "history": {"createdDate": "2025-01-01T00:00:00.000Z", "createdBy": {"displayName": "Mehmet"}},
                 "ancestors": [{"id": "1", "title": "Home"}, {"id": "10", "title": "Services"}],
                 "_links": {"webui": "/display/TEAM/Order+Guide"},
                 "body": {"storage": {"value": STORAGE}}})
    p = dg.g.nodes["conf:123"].props
    assert p["path"] == "Home / Services / Order Guide" and p["updated"] == "2026-11-01T07:00:00Z"
    assert p["url"] == "https://wiki.local/display/TEAM/Order+Guide" and p["sections"] == 4
    assert ("CHILD_OF", "conf:123", "conf:10") in dg.g.edges
    s = dg.g.nodes["conf:123#s2"].props
    assert s["heading_path"] == "API > Details" and s["page"] == "conf:123" and s["space"] == "TEAM"
    assert s["url"].endswith("#OrderGuide-Details")
    assert dg.g.nodes["conf:123#s0"].props["url"] == p["url"]   # intro section links to the page itself
    assert ("HAS_SECTION", "conf:123", "conf:123#s3") in dg.g.edges
    assert anchor("A b", "C  d") == "Ab-Cd"
    assert _cql_since("2026-11-02T08:30:00Z") == "2026-11-01 08:30"


def test_confluence_client_paging_and_auth():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        start = int(req.url.params["start"])
        body = {"results": [{"id": str(start + i)} for i in range(2)], "_links": {}}
        if start < 4:
            body["_links"]["next"] = "/rest/api/content?start=..."
        return httpx.Response(200, text=json.dumps(body))

    s = Settings(confluence_url="https://wiki.local", confluence_pat="tok", confluence_spaces=["TEAM"])
    cf = ConfluenceClient(s, transport=httpx.MockTransport(handler))
    assert cf.page_ids("TEAM") == {"0", "1", "2", "3", "4", "5"}
    assert [r.url.params["start"] for r in seen] == ["0", "2", "4"]   # server-capped pages: follow `next`
    assert seen[0].headers["Authorization"] == "Bearer tok" and seen[0].url.path == "/rest/api/content"
    assert seen[0].url.params["spaceKey"] == "TEAM"

    seen.clear()
    basic = ConfluenceClient(Settings(confluence_url="https://wiki.local", confluence_pat="pw",
                                      confluence_user="svc"), transport=httpx.MockTransport(handler))
    list(basic.changed_pages("TEAM", "2026-11-01 08:30"))
    assert seen[0].headers["Authorization"].startswith("Basic ")
    assert seen[0].url.path == "/rest/api/content/search"
    assert seen[0].url.params["cql"] == 'space = "TEAM" and type = page and lastmodified >= "2026-11-01 08:30"'


def test_confluence_client_shrinks_pages_on_timeout_and_retries_5xx():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        start, limit = int(req.url.params["start"]), int(req.url.params["limit"])
        calls.append((start, limit))
        if limit > 6:  # big pages are too slow for the server
            raise httpx.ReadTimeout("timed out", request=req)
        if len(calls) == 4:  # one transient gateway error
            return httpx.Response(503)
        ids = [i for i in range(start, min(start + limit, 20))]
        body = {"results": [{"id": str(i)} for i in ids], "_links": {"next": "x"} if ids[-1] < 19 else {}}
        return httpx.Response(200, text=json.dumps(body))

    s = Settings(confluence_url="https://wiki.local", confluence_pat="tok")
    cf = ConfluenceClient(s, transport=httpx.MockTransport(handler))
    cf.retry_waits = (0, 0)
    assert [p["id"] for p in cf.pages("TEAM")] == [str(i) for i in range(20)]
    assert calls[:4] == [(0, 25), (0, 12), (0, 6), (6, 6)] and calls[4] == (6, 6)   # 503 retried at same offset

    def always_slow(req):
        raise httpx.ReadTimeout("timed out", request=req)

    slow = ConfluenceClient(s, transport=httpx.MockTransport(always_slow))
    try:
        list(slow.pages("TEAM"))
        raise AssertionError("expected ReadTimeout")
    except httpx.ReadTimeout as e:
        msg = describe_error(e)
    assert msg.startswith("ReadTimeout on GET https://wiki.local/rest/api/content?") and "limit=1" in msg
