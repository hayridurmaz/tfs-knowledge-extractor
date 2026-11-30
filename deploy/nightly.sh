#!/bin/sh
# Nightly refresh on a docker compose server: code graph, then history, Confluence docs and embeddings.
# crontab -e:   0 2 * * * /opt/kg/deploy/nightly.sh >> /opt/kg/nightly.log 2>&1
set -u
cd "$(dirname "$0")/.." || exit 1
echo "=== $(date -Is) nightly start"
docker compose pull -q mcp || true                 # same image as ingest; picks up a new KG_IMAGE tag
docker compose up -d                               # restart the MCP server if its image changed
docker compose run --rm ingest ingest; code=$?     # exit 1 = some repos failed to fetch (graph still updated)
if [ "$code" -gt 1 ]; then
  echo "=== ingest failed ($code), skipping history"; exit "$code"
fi
docker compose run --rm ingest history; hcode=$?
docker compose run --rm ingest docs; dcode=$?      # no-op when KG_CONFLUENCE_* is not set
docker compose run --rm ingest embed; ecode=$?     # no-op when KG_EMBED_URL is not set; after docs so new text is embedded
echo "=== $(date -Is) nightly done (ingest=$code history=$hcode docs=$dcode embed=$ecode)"
[ "$code" -eq 0 ] && [ "$hcode" -eq 0 ] && [ "$dcode" -eq 0 ] && [ "$ecode" -eq 0 ]
