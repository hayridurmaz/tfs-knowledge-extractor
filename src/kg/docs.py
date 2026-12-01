"""Phase 3a: Confluence pages, split into sections, linked to code and history by exact mentions.

Pages come from the Confluence REST API in storage format (XHTML + `ac:`/`ri:` macros). Each page becomes a
`ConfluencePage` node and one `DocSection` per heading; the section text is plain text (lists, tables and code
blocks kept readable) and is full-text indexed through `doc`.

Links (`MENTIONS`) are exact matches of section text against names that already exist in the graph: work item
and PR numbers/URLs, repo names, endpoint paths, class/component names and FQNs. They are recomputed for every
section on every run, so newly loaded work items or classes get linked without re-reading Confluence. Semantic
(embedding) search comes later; this is the keyword half.

Doc facts carry `src='docs'`: the code sweep never deletes them. A changed page has its sections replaced; a page
that disappeared from the space is deleted. Watermarks: (:IngestState {id:'docs'}).
"""
from __future__ import annotations

import html
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser

from kg.build import norm_path
from kg.config import Settings
from kg.graph import Graph, tokens
from kg.history import pr_id, utc_iso, wi_id
from kg.progress import Progress

log = logging.getLogger(__name__)

MAX_TEXT = 20_000
EXCERPT = 600


def page_id(pid: str | int) -> str:
    return f"conf:{pid}"


# ---------------------------------------------------------------- storage format -> sections

@dataclass
class Section:
    heading: str
    level: int                     # 0 = text before the first heading
    path: list[str]                # heading path, outermost first
    parts: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        t = "".join(self.parts).replace("\xa0", " ")
        t = re.sub(r"[ \t]+\n", "\n", t)
        t = re.sub(r"\n[ \t]+", "\n", t)
        return re.sub(r"\n{3,}", "\n\n", t).strip()


_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_HEADINGS = {f"h{i}": i for i in range(1, 7)}


class _Storage(HTMLParser):
    BLOCK = {"p", "div", "tr", "pre", "table", "blockquote", "ul", "ol"}
    SKIP = {"ac:parameter", "style", "script"}   # macro parameters are configuration, not content

    def __init__(self, title: str) -> None:
        super().__init__(convert_charrefs=True)
        self.sections = [Section(title, 0, [])]
        self.stack: list[str] = []                # heading path
        self.levels: list[int] = []
        self.heading: list[str] | None = None     # collecting a heading's text
        self.heading_level = 0
        self.skip = 0
        self.macros: list[str] = []
        self.link_target = False                  # inside ac:link that already emitted the page title

    @property
    def cur(self) -> Section:
        return self.sections[-1]

    def _out(self, s: str) -> None:
        if self.heading is not None:
            self.heading.append(s)
        else:
            self.cur.parts.append(s)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skip += 1
            return
        if tag in _HEADINGS and not self.macros:
            self.heading, self.heading_level = [], _HEADINGS[tag]
        elif tag == "ac:structured-macro":
            name = a.get("ac:name", "")
            self.macros.append(name)
            if name in ("code", "noformat"):
                self._out("\n```\n")
        elif tag == "ac:link":
            self.link_target = False
        elif tag == "ri:page" and a.get("ri:content-title"):
            self._out(a["ri:content-title"])
            self.link_target = True
        elif tag == "ri:url" and a.get("ri:value"):
            self.cur.links.append(a["ri:value"])
        elif tag == "a" and a.get("href"):
            self.cur.links.append(a["href"])
        elif tag == "li":
            self._out("\n- ")
        elif tag in ("td", "th"):
            self._out(" | ")
        elif tag == "br":
            self._out("\n")
        elif tag in self.BLOCK:
            self._out("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in self.SKIP:
            self.skip -= 1

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if tag in _HEADINGS and self.heading is not None:
            text = re.sub(r"\s+", " ", "".join(self.heading)).strip()
            self.heading = None
            if not text:
                return
            level = self.heading_level
            while self.levels and self.levels[-1] >= level:
                self.levels.pop()
                self.stack.pop()
            self.levels.append(level)
            self.stack.append(text)
            self.sections.append(Section(text, level, list(self.stack)))
        elif tag == "ac:structured-macro":
            name = self.macros.pop() if self.macros else ""
            if name in ("code", "noformat"):
                self._out("\n```\n")
        elif tag == "ac:link":
            self.link_target = False
        elif tag in self.BLOCK or tag == "tr":
            self._out("\n")

    def handle_data(self, data):
        if self.skip or self.link_target:
            return
        self._out(data)


def storage_to_sections(title: str, storage: str) -> list[Section]:
    """Confluence storage XHTML -> sections split at headings (empty sections dropped)."""
    p = _Storage(title)
    p.feed(_CDATA.sub(lambda m: html.escape(m.group(1), quote=False), storage or ""))
    p.close()
    return [s for s in p.sections if s.text]


def anchor(page_title: str, heading: str) -> str:
    """Confluence Server heading anchor: '#PageTitle-HeadingText' with spaces removed."""
    return re.sub(r"\s+", "", page_title) + "-" + re.sub(r"\s+", "", heading)


# ---------------------------------------------------------------- mentions

_WI_TEXT = re.compile(r"(?<![\w&/])(?:AB#|#|(?:PBI|Bug|WI|Task|Feature|Epic|Work ?Item)\s*[-#: ]?\s*#?)(\d{3,8})\b",
                      re.IGNORECASE)
_WI_URL = re.compile(r"_workitems/(?:edit|view)/(\d+)", re.IGNORECASE)
_PR_URL = re.compile(r"/pullrequest/(\d+)", re.IGNORECASE)
_PR_TEXT = re.compile(r"\b(?:PR|Pull Request)\s*[#!]?\s*(\d{2,7})\b", re.IGNORECASE)
_PATH = re.compile(r"(?:https?://[^\s\"'<>|]+|(?<![\w.:/])/[\w{}:.\-]+(?:/[\w{}:.\-]+)+)")
_CAMEL = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b")
_FQN = re.compile(r"\b[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\.[A-Z]\w*\b")


@dataclass
class Lookup:
    """Names from the graph that documents may mention."""
    work_items: set[int] = field(default_factory=set)
    prs: set[int] = field(default_factory=set)
    repos: dict[str, str] = field(default_factory=dict)            # lower name -> id
    classes: dict[str, list[str]] = field(default_factory=dict)    # simple name -> ids
    fqns: dict[str, str] = field(default_factory=dict)             # fqn -> id
    endpoints: dict[str, list[str]] = field(default_factory=dict)  # path_norm -> ids
    _repo_re: re.Pattern | None = None

    def repo_re(self) -> re.Pattern | None:
        if self._repo_re is None and self.repos:
            names = sorted((n for n in self.repos if len(n) >= 4), key=len, reverse=True)
            if names:
                self._repo_re = re.compile(r"(?<![\w\-/.])(" + "|".join(map(re.escape, names)) + r")(?![\w\-])",
                                           re.IGNORECASE)
        return self._repo_re


def find_mentions(text: str, links: list[str], lk: Lookup) -> dict[str, tuple[str, float]]:
    """target id -> (kind, confidence). Only targets that exist in the graph are returned."""
    out: dict[str, tuple[str, float]] = {}

    def add(tid: str, kind: str, conf: float) -> None:
        if tid not in out or out[tid][1] < conf:
            out[tid] = (kind, conf)

    blob = text + "\n" + "\n".join(links)
    for rx, conf in ((_WI_URL, 1.0), (_WI_TEXT, 0.8)):
        for m in rx.finditer(blob):
            n = int(m.group(1))
            if n in lk.work_items:
                add(wi_id(n), "work_item", conf)
    for rx, conf in ((_PR_URL, 1.0), (_PR_TEXT, 0.7)):
        for m in rx.finditer(blob):
            n = int(m.group(1))
            if n in lk.prs:
                add(pr_id(n), "pull_request", conf)
    rr = lk.repo_re()
    if rr:
        for m in rr.finditer(blob):
            add(lk.repos[m.group(1).lower()], "repo", 0.9)
    for m in _PATH.finditer(blob):
        norm = norm_path(m.group(0).rstrip(".,;:)"))[0]
        if norm.count("/") < 2 or set(norm.strip("/").split("/")) <= {"{}"}:
            continue
        ids = lk.endpoints.get(norm, [])
        for eid in ids[:5]:
            add(eid, "endpoint", 0.8 if len(ids) == 1 else 0.6)
    for m in _FQN.finditer(text):
        if m.group(0) in lk.fqns:
            add(lk.fqns[m.group(0)], "class", 1.0)
    for m in _CAMEL.finditer(text):
        ids = lk.classes.get(m.group(0), [])
        if 0 < len(ids) <= 3:
            for cid in ids:
                add(cid, "class", 0.8 if len(ids) == 1 else 0.5)
    return out


# ---------------------------------------------------------------- pages -> graph

class DocsGraph:
    def __init__(self, base_url: str) -> None:
        self.g = Graph()
        self.base = base_url.rstrip("/")
        self.pages: list[str] = []

    def add_page(self, p: dict) -> str:
        pid = page_id(p["id"])
        title = p.get("title", "")
        space = (p.get("space") or {}).get("key") or (p.get("_expandable") or {}).get("space", "").rpartition("/")[2]
        version = p.get("version") or {}
        hist = p.get("history") or {}
        ancestors = p.get("ancestors") or []
        webui = (p.get("_links") or {}).get("webui", "")
        url = self.base + webui if webui else None
        sections = storage_to_sections(title, ((p.get("body") or {}).get("storage") or {}).get("value", ""))
        full = "\n\n".join(s.text for s in sections)
        self.g.node(pid, "ConfluencePage", name=title, title=title, page_id=str(p["id"]), space=space or None,
                    url=url, version=version.get("number"),
                    updated=utc_iso(version["when"]) if version.get("when") else None,
                    updated_by=(version.get("by") or {}).get("displayName"),
                    created=utc_iso(hist["createdDate"]) if hist.get("createdDate") else None,
                    created_by=(hist.get("createdBy") or {}).get("displayName"),
                    path=" / ".join([a.get("title", "") for a in ancestors] + [title]),
                    doc=full[:EXCERPT] or None, sections=len(sections), tokens=tokens(title))
        if ancestors:
            self.g.edge("CHILD_OF", pid, page_id(ancestors[-1]["id"]))
        for i, s in enumerate(sections):
            sid = f"{pid}#s{i}"
            self.g.node(sid, "DocSection", name=s.heading, heading_path=" > ".join(s.path) or title, level=s.level,
                        order=i, page=pid, page_title=title, space=space or None,
                        url=(url + "#" + anchor(title, s.heading)) if url and s.level else url,
                        doc=s.text[:MAX_TEXT], links=list(dict.fromkeys(s.links))[:100], tokens=tokens(s.heading))
            self.g.edge("HAS_SECTION", pid, sid, order=i)
        self.pages.append(pid)
        return pid


# ---------------------------------------------------------------- orchestration

def _cql_since(iso: str) -> str:
    """Watermark minus a day (covers server time zone differences), in CQL date format."""
    d = datetime.fromisoformat(iso.replace("Z", "+00:00")) - timedelta(days=1)
    return d.strftime("%Y-%m-%d %H:%M")


def run_docs(settings: Settings, full: bool = False, skip_fetch: bool = False) -> dict:
    from kg.sources.confluence import ConfluenceClient, describe_error
    from kg.store import Store

    t0 = time.time()
    stats: dict = {"spaces": settings.confluence_spaces, "pages_written": 0, "pages_deleted": 0, "failed": []}
    st = Store(settings)
    try:
        st.init_schema()
        state = st.state("docs")
        marks: dict[str, str] = dict(state.get("spaces") or {})
        if not skip_fetch:
            cf = ConfluenceClient(settings)
            for space in settings.confluence_spaces:
                try:
                    stats["pages_written"] += _sync_space(cf, st, settings, space, None if full else marks.get(space),
                                                          marks, stats)
                except Exception as e:  # one broken space must not stop the others
                    stats["failed"].append(space)
                    log.error("docs: space %s failed: %s", space, describe_error(e))
            st.save_state("docs", {"spaces": marks})
        stats.update(relink(st))
    finally:
        st.close()
    stats["seconds"] = round(time.time() - t0, 1)
    log.info("docs finished: %s", stats)
    return stats


def _sync_space(cf, st, settings: Settings, space: str, mark: str | None, marks: dict, stats: dict) -> int:
    t = time.time()
    dg = DocsGraph(settings.confluence_url)
    # The full id list (cheap) comes first: it is the total for the progress of a full read, and it finds the pages
    # deleted or moved away. A page created while this runs is kept too, because it is among the pages read.
    current = {page_id(i) for i in cf.page_ids(space)}
    pages = cf.changed_pages(space, _cql_since(mark)) if mark else cf.pages(space)
    prog = Progress(log, f"docs: space {space} pages", None if mark else len(current))
    newest = mark
    for p in pages:
        p.setdefault("space", {"key": space})
        dg.add_page(p)
        prog.add()
        when = (p.get("version") or {}).get("when")
        if when and (newest is None or utc_iso(when) > newest):
            newest = utc_iso(when)
    prog.finish()
    st.replace_doc_pages(dg.g, dg.pages)
    stats["pages_deleted"] += st.delete_doc_pages_except(space, current | set(dg.pages))
    if newest:
        marks[space] = newest
    log.info("docs: space %-20s %5d pages written in %.1fs", space, len(dg.pages), time.time() - t)
    return len(dg.pages)


def load_lookup(st) -> Lookup:
    lk = Lookup()
    lk.work_items = {r["n"] for r in st.run("MATCH (w:WorkItem) RETURN w.number AS n") if r["n"] is not None}
    lk.prs = {r["n"] for r in st.run("MATCH (p:PullRequest) RETURN p.number AS n") if r["n"] is not None}
    lk.repos = {r["name"].lower(): r["id"] for r in st.run("MATCH (r:Repository) RETURN r.name AS name, r.id AS id")}
    for r in st.run("MATCH (c:Node) WHERE (c:Class OR (c:Function AND c:Component)) AND NOT c:Test "
                    "RETURN c.name AS name, c.id AS id, c.fqn AS fqn"):
        if r["name"]:
            lk.classes.setdefault(r["name"], []).append(r["id"])
        if r["fqn"]:
            lk.fqns[r["fqn"]] = r["id"]
    for r in st.run("MATCH (e:Endpoint) RETURN e.path_norm AS p, e.id AS id"):
        if r["p"]:
            lk.endpoints.setdefault(r["p"], []).append(r["id"])
    return lk


def relink(st) -> dict:
    """Recompute MENTIONS for every section in the database."""
    t = time.time()
    lk = load_lookup(st)
    rows = []
    for r in st.run("MATCH (s:DocSection) RETURN s.id AS id, s.doc AS text, s.links AS links"):
        for tid, (kind, conf) in find_mentions(r["text"] or "", r["links"] or [], lk).items():
            rows.append({"s": r["id"], "t": tid, "p": {"kind": kind, "confidence": conf}})
    written = st.replace_mentions(rows)
    log.info("docs: %d mentions linked in %.1fs", written, time.time() - t)
    return {"mentions": written}
