"""Confluence Server / Data Center REST client (personal access token, or user + password/token)."""
from __future__ import annotations

import base64
import logging
import time
from typing import Iterator

import httpx

from kg.config import Settings

log = logging.getLogger(__name__)

PAGE_EXPAND = "body.storage,version,ancestors,history"
RETRY_STATUS = {429, 500, 502, 503, 504}


def describe_error(e: Exception) -> str:
    """'ReadTimeout on GET https://wiki/rest/api/content?...: timed out' instead of a bare 'timed out'."""
    text = f"{type(e).__name__}: {e}"
    try:
        req = e.request  # httpx errors carry the request; others (and some httpx ones) do not
    except (AttributeError, RuntimeError):
        return text
    return f"{type(e).__name__} on {req.method} {req.url}: {e}"


class ConfluenceClient:
    retry_waits: tuple[float, ...] = (2.0, 5.0, 15.0)  # pauses between attempts of one request

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        if not (settings.confluence_url and settings.confluence_pat):
            raise ValueError("KG_CONFLUENCE_URL and KG_CONFLUENCE_PAT must be set")
        self.s = settings
        if settings.confluence_user:  # older servers without PATs: basic auth with user + password/token
            raw = f"{settings.confluence_user}:{settings.confluence_pat}".encode()
            auth = "Basic " + base64.b64encode(raw).decode()
        else:  # Confluence Data Center 7.9+ personal access token
            auth = f"Bearer {settings.confluence_pat}"
        self.http = httpx.Client(
            base_url=f"{settings.confluence_url}/rest/api/",
            headers={"Authorization": auth, "Accept": "application/json"},
            verify=settings.tls_verify,
            # A slow page (large bodies) needs a long read timeout; an unreachable host should fail fast.
            timeout=httpx.Timeout(settings.confluence_timeout, connect=30),
            transport=transport,
        )

    def _get(self, path: str, **params) -> dict:
        """GET with retries on connection errors, 429 and 5xx. A read timeout is raised at once: asking for the
        same page again is usually just as slow, so `_paged` asks for a smaller one instead."""
        for wait in (*self.retry_waits, None):
            try:
                r = self.http.get(path, params=params)
            except httpx.ReadTimeout:
                raise
            except httpx.TransportError as e:
                if wait is None:
                    raise
                log.warning("confluence: %s, retrying in %.0fs", describe_error(e), wait)
                time.sleep(wait)
                continue
            if r.status_code in RETRY_STATUS and wait is not None:
                log.warning("confluence: HTTP %d on %s, retrying in %.0fs", r.status_code, r.request.url, wait)
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r.json()
        raise AssertionError("unreachable")

    def _paged(self, path: str, limit: int, **params) -> Iterator[dict]:
        """Follows start/limit paging. The server may return fewer results than `limit` (it caps page size when
        bodies are expanded), so the end is detected by the missing `_links.next`, not by a short page.
        A read timeout halves the page size (down to one page per request) and retries the same offset."""
        start = 0
        while True:
            try:
                data = self._get(path, start=start, limit=limit, **params)
            except httpx.ReadTimeout:
                if limit <= 1:
                    raise
                limit = max(1, limit // 2)
                log.warning("confluence: %s timed out at start=%d, retrying with limit=%d", path, start, limit)
                continue
            results = data.get("results", [])
            yield from results
            if not results or not (data.get("_links") or {}).get("next"):
                return
            start += len(results)

    def space(self, key: str) -> dict:
        return self._get(f"space/{key}")

    def pages(self, space: str) -> Iterator[dict]:
        """All current pages of a space, with storage body, version, ancestors and history."""
        return self._paged("content", 25, spaceKey=space, type="page", status="current", expand=PAGE_EXPAND)

    def changed_pages(self, space: str, since: str) -> Iterator[dict]:
        """Pages modified on or after `since` ('YYYY-MM-DD HH:MM', server time zone)."""
        cql = f'space = "{space}" and type = page and lastmodified >= "{since}"'
        return self._paged("content/search", 25, cql=cql, expand=PAGE_EXPAND)

    def page_ids(self, space: str) -> set[str]:
        """Ids of all current pages (cheap listing, used to detect deleted pages)."""
        return {str(p["id"]) for p in self._paged("content", 200, spaceKey=space, type="page", status="current")}
