# bulletproof-process-knowledge-mcp

MCP server exposing the `process_knowledge` Qdrant collection through three tools:

![bulletproof-process-knowledge-mcp — overview](docs/media/infographic.png)

> Deep-dive docs live in [`docs/`](docs/); generated media (infographic, slide deck, video overview, briefing report) live in [`media/`](media/). The media describe 1.0.6 as shipped in Bulletproof suite v1.0.0 (2026-11-28); `docs/` describes the current release.
> The media files were generated for 1.0.0 and are not regenerated each release: where they differ from `docs/`, `docs/` is current.

| Tool | Purpose |
|------|---------|
| `process_query` | Semantic search over the process knowledge base |
| `process_lookup` | Exact-id record lookup |
| `process_validate` | Validate a candidate record + detect duplicates |

## Quick Start

The server is **read-only** — it queries an existing `process_knowledge` Qdrant
collection and never writes to it. [`ingest.py`](ingest.py) is the companion
writer that creates and populates that collection, and
[`examples/knowledge/`](examples/knowledge/) holds a working corpus you can use
to verify the whole path end to end.

```bash
pip install -r requirements.txt

# 1. Start Qdrant (skip if you already run one). compose.yaml pins the image by
#    digest and publishes it on 127.0.0.1:6333 (PKM_QDRANT_PORT=<port> to move it,
#    then export QDRANT_URL=http://localhost:<port>).
docker compose up -d qdrant

# 2. Inspect what would be written — contacts nothing
python ingest.py --knowledge-root examples/knowledge --dry-run

# 3. Create the collection and load the example records
python ingest.py --knowledge-root examples/knowledge

# 4. Query it
export SCHEMA_PATH=examples/knowledge/_schema.yaml
python server.py query  '{"query":"disable root ssh access","limit":3}'
python server.py lookup '{"id":"SEC-CIS-001","domain":"security.cis_controls"}'
```

Then replace `examples/knowledge/` with your own YAML and re-run `ingest.py`.
Re-ingesting is idempotent: point ids are derived deterministically from
`{domain}/{id}`, so a record with an unchanged domain and id is updated in
place. Use `--recreate` to drop and rebuild the collection from scratch.

### All in Docker (no Python on the host)

```bash
docker compose up -d qdrant        # Qdrant, pinned by digest, on 127.0.0.1:6333
docker compose run --rm ingest     # pulls the published image, loads ./examples/knowledge
docker compose run --rm -T server  # the MCP server on stdio: what an MCP host runs
docker compose down -v             # stop and delete the Qdrant data
```

`KNOWLEDGE_DIR=/path/to/knowledge` points `ingest` and `server` at your own corpus
(it must hold a `_schema.yaml`). Ports used across the suite are listed in the
[shared port table](https://github.com/BulletproofSoftwareAI/bulletproof-marketplace/blob/main/PORTS.md);
this server speaks stdio and opens no port of its own.

### Authoring knowledge

Each YAML file holds a `records:` list; files beginning with `_` (such as
`_schema.yaml`) are skipped by the ingester. Four knowledge types are supported
— `rule`, `sop`, `edge_case` and `decision_tree` — and
[`examples/knowledge/_schema.yaml`](examples/knowledge/_schema.yaml) declares
the fields each one requires. `process_validate` enforces exactly that schema,
so edit it to match your own conventions.

## Configuration

| Env var | Default | Notes |
|---------|---------|-------|
| `QDRANT_URL` | `http://localhost:6333` | Qdrant HTTP REST endpoint |
| `QDRANT_API_KEY` | _(none)_ | Optional; sent as the `api-key` header |
| `QDRANT_API_KEY_FILE` | _(none)_ | Optional; read the key from this file instead (owner/group-only permissions; no symbolic link anywhere in the path, so on macOS give `/private/tmp/...`, not `/tmp/...`). Setting both is an error |
| `QDRANT_API_KEY_ALLOWED_HOSTS` | _(none)_ | Optional; the only hosts the key is sent to (comma- or space-separated). Unset: a key from `QDRANT_API_KEY_FILE` goes only to `localhost`, `127.0.0.1`, `::1` and `qdrant`; a key from `QDRANT_API_KEY` is not host-checked, as before. A request carrying the key never follows a redirect. See [Where the key may be sent](docs/ADMINISTRATOR.md#where-the-key-may-be-sent) |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | 384-dim. `ingest.py` sizes the collection from the model; the server and `ingest.py` must use the same model |
| `EMBEDDING_MODEL_DIR` | _(none)_ | Optional absolute path holding the model files; when set the model is never downloaded. Fill it with `python fetch_model.py --dest DIR`, check it with `--verify DIR` |
| `SCHEMA_PATH` | `/knowledge/_schema.yaml` | Knowledge schema for validation |
| `KNOWLEDGE_ROOT` | `examples/knowledge` | `ingest.py` only: default for `--knowledge-root`. The server does not read it |
| `AUDIT_BUS_URL` | _(none)_ | Optional POST endpoint for tool invocation events |
| `DUPLICATE_THRESHOLD` | `0.85` | Cosine similarity at or above this flags potential duplicate |

## Running

### Local (stdio for MCP host)
```
pip install -r requirements.txt
python server.py
```

### Docker
```
docker build -t process-knowledge-mcp .
docker run --rm -i \
  --add-host=host.docker.internal:host-gateway \
  -e QDRANT_URL=http://host.docker.internal:6333 \
  -e QDRANT_API_KEY="$QDRANT_API_KEY" \
  -v /path/to/knowledge:/knowledge:ro \
  process-knowledge-mcp
```

Inside a container, `localhost` is the container itself, not your machine, so
`http://localhost:6333` would never reach the Qdrant started in the Quick Start
(that one publishes port 6333 on the host). `host.docker.internal` is the host
as seen from a container: Docker Desktop (macOS, Windows) defines it already,
and on Linux the `--add-host=host.docker.internal:host-gateway` line defines it
(it is harmless on Docker Desktop).

If Qdrant runs as a container instead, put both containers on one user-defined
network and address Qdrant by its container name. `qdrant` is also the image's
default (`QDRANT_URL=http://qdrant:6333`), so no `-e QDRANT_URL` is needed:

```
docker network create pk-net
docker run -d --name qdrant --network pk-net \
  qdrant/qdrant:v1.20.0@sha256:9bfc89f9914fc14876a88c05270685921a55b8877b254a98bcc1cc2f0a424cd2
docker run --rm -i --network pk-net \
  -e QDRANT_API_KEY="$QDRANT_API_KEY" \
  -v /path/to/knowledge:/knowledge:ro \
  process-knowledge-mcp
```

### CLI test mode
```
python server.py query  '{"query":"docker security","limit":3}'
python server.py lookup '{"id":"SEC-CIS-001"}'
python server.py validate '{"candidate":{"id":"DEV-NEW-001","knowledge_type":"rule","name":"x","condition":"y","action":"z","domain":"development.testing","source":"manual","effective_date":"2026-05-01","status":"active"},"target_domain":"development"}'
```

## Tests

The test suite is fully offline — no Qdrant, no network, and no embedding model
required. It covers the ingest/server point-id contract, the shipped examples,
and `process_validate`'s behaviour when the backend is unreachable, plus
offline model loading (with a tiny model the tests build), `fetch_model.py`,
`QDRANT_API_KEY_FILE` and where the key may be sent (against local HTTP
listeners on 127.0.0.1 only).

```bash
pip install pytest
python -m pytest
```

## MCP Host Registration

Add to `mcp.json` or equivalent host config:
```json
{
  "process-knowledge": {
    "command": "docker",
    "args": ["run", "--rm", "-i",
             "--add-host=host.docker.internal:host-gateway",
             "-e", "QDRANT_URL=http://host.docker.internal:6333",
             "-e", "QDRANT_API_KEY",
             "-v", "/path/to/knowledge:/knowledge:ro",
             "process-knowledge-mcp"]
  }
}
```

The host starts a fresh container (the `process-knowledge-mcp` image built
above) for each session and removes it afterwards. `-e QDRANT_API_KEY` with no
value passes the variable through from the MCP host's own environment; drop it
if your Qdrant has no key.

Or stdio direct:
```json
{
  "process-knowledge": {
    "command": "python",
    "args": ["/path/to/bulletproof-process-knowledge-mcp/server.py"],
    "env": {
      "QDRANT_URL": "http://localhost:6333",
      "QDRANT_API_KEY": "<secret>",
      "SCHEMA_PATH": "/path/to/knowledge/_schema.yaml"
    }
  }
}
```


## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
