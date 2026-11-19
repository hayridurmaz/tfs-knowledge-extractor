"""Confluence Server / Data Center REST client (personal access token, or user + password/token)."""
from __future__ import annotations

import base64
from typing import Iterator

import httpx

from kg.config import Settings

PAGE_EXPAND = "body.storage,version,ancestors,history"


class ConfluenceClient:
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
            timeout=60,
            transport=transport,
        )

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params)
        r.raise_for_status()
        return r.json()

    def _paged(self, path: str, limit: int, **params) -> Iterator[dict]:
        """Follows start/limit paging. The server may return fewer results than `limit` (it caps page size when
        bodies are expanded), so the end is detected by the missing `_links.next`, not by a short page."""
        start = 0
        while True:
            data = self._get(path, start=start, limit=limit, **params)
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
