"""Settings read from KG_* environment variables."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(f"KG_{name}", default)


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    return default if v == "" else v.strip().lower() in ("1", "true", "yes", "on")


def _opt(name: str) -> str | None:
    """Unset or empty = None (use the default); otherwise the text, with a literal \\n as a newline."""
    v = _env(name)
    return v.replace("\\n", "\n") if v else None


@dataclass(frozen=True)
class Settings:
    # Azure DevOps Server, e.g. https://tfs.acme.local/tfs/DefaultCollection
    ado_url: str = field(default_factory=lambda: _env("ADO_URL").rstrip("/"))
    ado_project: str = field(default_factory=lambda: _env("ADO_PROJECT"))
    ado_pat: str = field(default_factory=lambda: _env("ADO_PAT"))
    # 5.0 works on Azure DevOps Server 2019 and newer.
    ado_api_version: str = field(default_factory=lambda: _env("ADO_API_VERSION", "5.0"))
    # Regexes on repo names (empty = no filter).
    repo_include: str = field(default_factory=lambda: _env("REPO_INCLUDE"))
    repo_exclude: str = field(default_factory=lambda: _env("REPO_EXCLUDE"))

    # TLS for on-prem endpoints: a CA bundle path, or disable verification (not recommended).
    ca_bundle: str = field(default_factory=lambda: _env("CA_BUNDLE"))
    verify_ssl: bool = field(default_factory=lambda: _bool("VERIFY_SSL", True))

    # Phase 2 history: how far back the first run goes, and which work item types are loaded.
    history_months: int = field(default_factory=lambda: int(_env("HISTORY_MONTHS", "24")))
    work_item_types: list[str] = field(default_factory=lambda: [t.strip() for t in _env(
        "WORK_ITEM_TYPES", "Product Backlog Item,Bug,Feature,Epic,Task,User Story").split(",") if t.strip()])

    # Phase 3 docs: Confluence Server/Data Center, e.g. https://wiki.acme.local (or .../confluence).
    # PAT (Data Center 7.9+) is sent as a Bearer token; set CONFLUENCE_USER to use basic auth instead.
    confluence_url: str = field(default_factory=lambda: _env("CONFLUENCE_URL").rstrip("/"))
    confluence_spaces: list[str] = field(default_factory=lambda: [s.strip() for s in _env(
        "CONFLUENCE_SPACE").split(",") if s.strip()])
    confluence_pat: str = field(default_factory=lambda: _env("CONFLUENCE_PAT"))
    confluence_user: str = field(default_factory=lambda: _env("CONFLUENCE_USER"))
    # Read timeout per request in seconds; pages are fetched with their full storage body.
    confluence_timeout: float = field(default_factory=lambda: float(_env("CONFLUENCE_TIMEOUT", "120")))

    # Phase 3b embeddings: an OpenAI-compatible endpoint, e.g. https://llm.acme.local/v1 (POST {url}/embeddings).
    # Empty URL = no embeddings, `search` stays keyword-only.
    embed_url: str = field(default_factory=lambda: _env("EMBED_URL").rstrip("/"))
    embed_api_key: str = field(default_factory=lambda: _env("EMBED_API_KEY"))
    embed_model: str = field(default_factory=lambda: _env("EMBED_MODEL", "Qwen3-Embedding-8B"))
    # Stored vector size. Sent as `dimensions`; if the server rejects that, vectors are cut and re-normalized here.
    embed_dims: int = field(default_factory=lambda: int(_env("EMBED_DIMS", "1024")))
    embed_batch: int = field(default_factory=lambda: int(_env("EMBED_BATCH", "32")))
    embed_timeout: float = field(default_factory=lambda: float(_env("EMBED_TIMEOUT", "120")))
    # Characters of text per node (0 = by model: 1500 for e5's 512 tokens, 8000 otherwise).
    embed_max_chars: int = field(default_factory=lambda: int(_env("EMBED_MAX_CHARS", "0")))
    # Node labels to embed. Method/Function/Commit are possible but large; they are off by default.
    embed_kinds: list[str] = field(default_factory=lambda: [k.strip() for k in _env(
        "EMBED_KINDS", "DocSection,WorkItem,PullRequest,Class").split(",") if k.strip()])
    # Text put before queries / documents. Unset = by model (e5: "query: "/"passage: ", Qwen3: an instruction).
    embed_query_prefix: str | None = field(default_factory=lambda: _opt("EMBED_QUERY_PREFIX"))
    embed_doc_prefix: str | None = field(default_factory=lambda: _opt("EMBED_DOC_PREFIX"))

    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "./data")))

    neo4j_uri: str = field(default_factory=lambda: _env("NEO4J_URI", "bolt://localhost:7687"))
    neo4j_user: str = field(default_factory=lambda: _env("NEO4J_USER", "neo4j"))
    neo4j_password: str = field(default_factory=lambda: _env("NEO4J_PASSWORD", "neo4j"))
    neo4j_database: str = field(default_factory=lambda: _env("NEO4J_DATABASE", "neo4j"))

    mcp_host: str = field(default_factory=lambda: _env("MCP_HOST", "0.0.0.0"))
    mcp_port: int = field(default_factory=lambda: int(_env("MCP_PORT", "8000")))

    def repo_allowed(self, name: str) -> bool:
        """KG_REPO_INCLUDE / KG_REPO_EXCLUDE applied to a repo name (regex search; empty = no filter)."""
        if self.repo_include and not re.search(self.repo_include, name):
            return False
        return not (self.repo_exclude and re.search(self.repo_exclude, name))

    @property
    def mirrors_dir(self) -> Path:
        return self.data_dir / "mirrors"

    @property
    def cache_path(self) -> Path:
        return self.data_dir / "parse_cache.sqlite"

    @property
    def tls_verify(self) -> bool | str:
        if self.ca_bundle:
            return self.ca_bundle
        return self.verify_ssl
