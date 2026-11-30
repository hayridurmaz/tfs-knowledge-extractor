import json
import math

import httpx
import pytest

from kg.config import Settings
from kg.embed import (QWEN_QUERY_PREFIX, Embedder, EmbeddingError, max_chars, node_text, normalize, prefixes, rrf,
                      text_hash)


def _settings(**kw):
    return Settings(**{"embed_url": "http://emb.local/v1", "embed_dims": 4, "embed_batch": 8, **kw})


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(texts, size=6):
    # deterministic vectors, returned out of order to check the client sorts by `index`
    data = [{"index": i, "embedding": [float(len(t)), 1.0] + [0.5] * (size - 2)} for i, t in enumerate(texts)]
    return httpx.Response(200, json={"data": list(reversed(data))})


def test_normalize_truncates_and_scales():
    v = normalize([3.0, 4.0, 100.0], 2)
    assert v == [0.6, 0.8]
    assert normalize([0.0, 0.0], 2) == [0.0, 0.0]


def test_prefixes_and_text_limit_follow_the_model():
    assert prefixes(_settings()) == (QWEN_QUERY_PREFIX, "")
    assert prefixes(_settings(embed_model="intfloat/multilingual-e5-large")) == ("query: ", "passage: ")
    assert prefixes(_settings(embed_query_prefix="Q: ", embed_doc_prefix="D: ")) == ("Q: ", "D: ")
    assert max_chars(_settings()) == 8000 and max_chars(_settings(embed_model="multilingual-e5-large")) == 1500
    assert max_chars(_settings(embed_max_chars=99)) == 99


def test_text_hash_changes_with_model_size_and_text():
    a = text_hash(_settings(), "x")
    assert a == text_hash(_settings(), "x")
    assert len({a, text_hash(_settings(), "y"), text_hash(_settings(embed_dims=8), "x"),
                text_hash(_settings(embed_model="other"), "x")}) == 4


def test_node_texts():
    sec = node_text(["Node", "DocSection"], {"page_title": "Order API", "heading_path": "Order API",
                                             "doc": "Siparis iptali"})
    assert sec == "Order API\nSiparis iptali"           # heading equal to the title is not repeated
    wi = node_text(["Node", "WorkItem", "Bug"], {"type": "Hata", "number": 42, "title": "Iptal calismiyor",
                                                 "tags": ["odeme"], "doc": "Adimlar"})
    assert wi.startswith("Hata 42: Iptal calismiyor\nTags: odeme\nAdimlar")
    cls = node_text(["Node", "Class"], {"kind": "class", "fqn": "a.b.OrderService", "repo": "order-service",
                                        "annotations": ["@Service"], "doc": "Orders."},
                    members=["void cancel(Long id)", "Order place(Order o)"])
    assert cls == ("class a.b.OrderService (order-service)\n@Service\nOrders.\n"
                   "Members: void cancel(Long id); Order place(Order o)")
    m = node_text(["Node", "Method"], {"class_fqn": "a.B", "signature": "void x()", "repo": "r", "path": "p",
                                       "code": "void x() {}"})
    assert m.startswith("a.B.void x()\n(r p)\nvoid x() {}")
    assert len(node_text(["Node", "PullRequest"], {"number": 1, "title": "t", "doc": "d" * 50}, limit=20)) == 20
    assert node_text(["Node", "Class"], {}) == "class None (None)"


def test_embedder_sends_batches_with_prefix_and_dimensions():
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        assert req.url == "http://emb.local/v1/embeddings"
        return _ok(body["input"], size=4)

    e = Embedder(_settings(embed_batch=2, embed_doc_prefix="passage: "), http=_client(handler))
    vecs = e.embed_documents(["a", "bb", "ccc"])
    assert [len(b["input"]) for b in bodies] == [2, 1]
    assert bodies[0]["input"] == ["passage: a", "passage: bb"] and bodies[0]["dimensions"] == 4
    assert all(len(v) == 4 and math.isclose(sum(x * x for x in v), 1.0) for v in vecs)
    assert vecs[0][0] < vecs[1][0]            # order follows `index`, not the response order


def test_embedder_drops_dimensions_when_refused():
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append("dimensions" in body)
        if "dimensions" in body:
            return httpx.Response(400, text="This model does not support matryoshka representation")
        return _ok(body["input"], size=6)

    e = Embedder(_settings(), http=_client(handler))
    v = e.embed_query("iptal")
    assert seen == [True, False] and len(v) == 4 and math.isclose(sum(x * x for x in v), 1.0)
    e.embed_query("again")
    assert seen == [True, False, False]       # remembered


def test_embedder_retries_then_splits_and_reports_bad_input():
    calls = []

    def handler(req):
        texts = json.loads(req.content)["input"]
        calls.append(len(texts))
        if len(calls) == 1:
            return httpx.Response(503)
        if any("BAD" in t for t in texts):
            return httpx.Response(413 if len(texts) > 1 else 400, text="too long")
        return _ok(texts, size=4)

    e = Embedder(_settings(embed_dims=0), http=_client(handler), sleep=lambda s: None)
    assert len(e.embed_documents(["a", "b"])) == 2        # 503, then retried
    with pytest.raises(EmbeddingError) as err:
        e.embed_documents(["x", "BAD"])
    assert err.value.client_error


def test_embedder_server_errors_are_not_client_errors():
    e = Embedder(_settings(), http=_client(lambda req: httpx.Response(500)), sleep=lambda s: None)
    with pytest.raises(EmbeddingError) as err:
        e.embed_query("x")
    assert not err.value.client_error


def test_rrf_fuses_and_marks_sources():
    kw = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    sem = [{"id": "c"}, {"id": "d"}]
    out = rrf(kw, sem, limit=3)
    assert [x["id"] for x in out] == ["c", "a", "b"]
    assert out[0]["via"] == ["keyword", "semantic"] and out[1]["via"] == ["keyword"]


def test_configuration_errors_stop_at_once():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, text="bad key")

    e = Embedder(_settings(), http=_client(handler), sleep=lambda s: None)
    with pytest.raises(EmbeddingError) as err:
        e.embed_documents(["a", "b", "c", "d"])
    assert len(calls) == 1 and not err.value.client_error and e.send_dims   # no split, `dimensions` kept


def test_dimensions_fallback_after_retries_does_not_crash():
    codes = iter([503, 503, 503, 400])

    def handler(req):
        code = next(codes, 200)
        return _ok(json.loads(req.content)["input"]) if code == 200 else httpx.Response(code)

    e = Embedder(_settings(), http=_client(handler), sleep=lambda s: None)
    assert len(e.embed_documents(["a"])[0]) == 4 and not e.send_dims


def test_query_embedding_does_not_retry():
    calls = []

    def handler(req):
        calls.append(req.extensions.get("timeout"))
        return httpx.Response(503)

    e = Embedder(_settings(), http=_client(handler), sleep=lambda s: pytest.fail("no sleep on the query path"))
    with pytest.raises(EmbeddingError):
        e.embed_query("x")
    assert len(calls) == 1 and calls[0]["read"] == 15
