"""Command line: kg schema | ingest | history | docs | embed | serve | stats."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from kg.config import Settings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kg", description="Team code knowledge graph")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("schema", help="create Neo4j constraints and indexes")
    ing = sub.add_parser("ingest", help="fetch repos, parse, build and load the code graph")
    ing.add_argument("--local-path", type=Path, help="index sub-folders of this directory instead of ADO mirrors")
    ing.add_argument("--skip-fetch", action="store_true", help="use existing mirrors without fetching")
    ing.add_argument("--repos", help="comma-separated repo names to fetch (the graph is still built from all mirrors)")
    ing.add_argument("--dry-run", action="store_true", help="build the graph and print stats, do not write Neo4j")
    hist = sub.add_parser("history", help="load commits, pull requests and work items (needs mirrors from ingest)")
    hist.add_argument("--repos", help="comma-separated repo names (default: all mirrors)")
    hist.add_argument("--skip-prs", action="store_true", help="do not call the pull request API")
    hist.add_argument("--skip-work-items", action="store_true", help="do not call the work item API")
    hist.add_argument("--full-work-items", action="store_true",
                      help="re-read work items over the whole history window (ignore the watermark)")
    docs = sub.add_parser("docs", help="load Confluence pages and link them to code and work items")
    docs.add_argument("--full", action="store_true", help="re-read every page (ignore the watermark)")
    docs.add_argument("--relink-only", action="store_true",
                      help="do not call Confluence, only recompute MENTIONS for the pages already loaded")
    emb = sub.add_parser("embed", help="compute embeddings for semantic search (needs KG_EMBED_URL)")
    emb.add_argument("--full", action="store_true", help="re-embed every node (ignore the stored text hashes)")
    emb.add_argument("--kinds", help="comma-separated labels (default: KG_EMBED_KINDS)")
    sub.add_parser("serve", help="run the MCP server (streamable HTTP)")
    sub.add_parser("stats", help="print node/relationship counts from Neo4j")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("neo4j", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    s = Settings()

    if args.cmd == "schema":
        from kg.store import Store
        st = Store(s)
        st.init_schema()
        st.close()
        print("schema ok")
        return 0

    if args.cmd == "ingest":
        return _ingest(s, args)

    if args.cmd == "history":
        from kg.history import run_history
        stats = run_history(s, set(args.repos.split(",")) if args.repos else None, args.skip_prs,
                            args.skip_work_items, args.full_work_items)
        print(json.dumps(stats, indent=2))
        return 1 if stats["repos_failed"] else 0

    if args.cmd == "docs":
        if not args.relink_only and not (s.confluence_url and s.confluence_spaces and s.confluence_pat):
            print("Confluence not configured (KG_CONFLUENCE_URL, KG_CONFLUENCE_SPACE, KG_CONFLUENCE_PAT), skipping")
            return 0
        from kg.docs import run_docs
        stats = run_docs(s, full=args.full, skip_fetch=args.relink_only)
        print(json.dumps(stats, indent=2))
        return 1 if stats["failed"] else 0

    if args.cmd == "embed":
        if not s.embed_url:
            print("Embeddings not configured (KG_EMBED_URL), skipping")
            return 0
        from kg.embed import run_embed
        stats = run_embed(s, full=args.full, kinds=args.kinds.split(",") if args.kinds else None)
        print(json.dumps(stats, indent=2))
        return 1 if stats["failed"] else 0

    if args.cmd == "serve":
        from kg.mcp_server import serve
        serve(s)
        return 0

    if args.cmd == "stats":
        from kg.store import Store
        st = Store(s)
        labels = st.run("MATCH (n:Node) UNWIND labels(n) AS l WITH l WHERE l <> 'Node' "
                        "RETURN l, count(*) AS c ORDER BY c DESC")
        rels = st.run("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS c ORDER BY c DESC")
        state = st.run("MATCH (s:IngestState) RETURN s")
        st.close()
        print(json.dumps({"labels": {r["l"]: r["c"] for r in labels}, "relationships": {r["t"]: r["c"] for r in rels},
                          "ingest": [dict(r["s"]) for r in state]}, indent=2, default=str))
        return 0
    return 1


def _ingest(s: Settings, args) -> int:
    from kg.pipeline import ParseCache, build, fetch_mirrors, new_run_id, snapshots

    log = logging.getLogger("kg.ingest")
    t0 = time.time()
    failed: list[str] = []
    if not args.local_path and not args.skip_fetch:
        only = set(args.repos.split(",")) if args.repos else None
        failed = fetch_mirrors(s, only)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    snaps = snapshots(s, args.local_path)
    if not snaps:
        log.error("no repositories found (mirrors dir: %s)", s.mirrors_dir)
        return 2
    graph = build(snaps, ParseCache(s.cache_path))
    if args.dry_run:
        from collections import Counter
        print(json.dumps({"nodes": dict(Counter(n.label for n in graph.nodes.values())),
                          "edges": dict(Counter(e.type for e in graph.edges.values()))}, indent=2))
        return 0
    from kg.store import Store
    st = Store(s)
    try:
        st.init_schema()
        stats = st.write_graph(graph, new_run_id(), [x.name for x in snaps], full=True)
    finally:
        st.close()
    log.info("ingest finished in %.1fs: %s; fetch failures: %s", time.time() - t0, stats, failed or "none")
    # A failed fetch keeps the previous mirror state in the graph, but the CronJob should still be flagged.
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
