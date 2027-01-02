# Installation

`bulletproof-process-knowledge-mcp` is a single-file Python MCP server
(`server.py`). It speaks MCP over **stdio** and requires a reachable
[Qdrant](https://qdrant.tech) instance that already contains a
`process_knowledge` collection.

## Prerequisites

- **Python 3.12** (the version CI, the hash lock and the Docker image use; 3.11 is untested).
- **A Qdrant instance** reachable over HTTP REST with a `process_knowledge`
  collection populated with 384-dimension vectors. This repository provides
  both: `docker compose up -d qdrant` starts a digest-pinned Qdrant on
  `127.0.0.1:6333` ([`compose.yaml`](../compose.yaml)), and
  [`ingest.py`](../ingest.py) creates and loads the collection
  (`python ingest.py --knowledge-root examples/knowledge`); see the
  [README Quick Start](../README.md#quick-start).
- On first run the server downloads the `sentence-transformers/all-MiniLM-L6-v2`
  model (~90 MB). The Docker image pre-bakes it at build time. For a host or
  image with no network at run time, fetch it once with
  `python fetch_model.py --dest DIR` and set `EMBEDDING_MODEL_DIR=DIR`
  (see [ADMINISTRATOR.md](ADMINISTRATOR.md#running-with-no-network)).

## Option A — Local (stdio)

```bash
pip install -r requirements.txt
python server.py
```

`python server.py` with no arguments enters the MCP stdio loop and blocks
waiting for a host. To exercise it without an MCP host, use the CLI test mode
(see below).

### Direct dependencies

From `requirements.txt` (exact pins; see [SBOM.md](SBOM.md) for the full tree):

```
mcp==1.30.0
qdrant-client[fastembed]==1.20.0
pydantic==2.13.4
pyyaml==6.0.3
requests==2.34.2
```

Embeddings come from the `fastembed` extra on `qdrant-client` (ONNX runtime —
no `torch`). For a byte-identical environment install the full pinned tree
instead:

```bash
pip install -r requirements.lock.txt   # 55 packages, all pinned, sha256 hash-locked
```

> Note: the server talks to Qdrant over raw HTTP via `requests`; `qdrant-client`
> is declared as a dependency but the runtime query paths in `server.py` use the
> REST API directly.

## Option B — Docker

With Docker Compose, [`compose.yaml`](../compose.yaml) runs the published image next to its own Qdrant; the
README has the [commands](../README.md#all-in-docker-no-python-on-the-host).

The `compose.yaml` inside a release tag names the image of the release before it, because an image
digest exists only after the release. Every release after 1.0.9 therefore attaches
`bulletproof-process-knowledge-mcp-docker-compose.yml`: the same file, set to exactly that release's
image. To install one release, check out its tag and put that file in place of `compose.yaml`.
Set `v` to the release, newer than 1.0.9. On macOS, write `shasum -a 256` for `sha256sum`:

```bash
v=X.Y.Z
base=https://github.com/BulletproofSoftwareAI/bulletproof-process-knowledge-mcp/releases/download/v$v
curl -fsSLO "$base/bulletproof-process-knowledge-mcp-docker-compose.yml"
curl -fsSLO "$base/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS &&
  mv bulletproof-process-knowledge-mcp-docker-compose.yml compose.yaml &&
  docker compose up -d qdrant
```

To build the image yourself:

```bash
docker build -t process-knowledge-mcp .

# Qdrant running on the host (e.g. `docker compose up -d qdrant` from this repo):
docker run --rm -i \
  --add-host=host.docker.internal:host-gateway \
  -e QDRANT_URL=http://host.docker.internal:6333 \
  -e QDRANT_API_KEY="$QDRANT_API_KEY" \
  -v /path/to/knowledge:/knowledge:ro \
  process-knowledge-mcp

# Qdrant running as a container named `qdrant` on a shared user-defined network:
docker run --rm -i --network pk-net \
  -e QDRANT_API_KEY="$QDRANT_API_KEY" \
  -v /path/to/knowledge:/knowledge:ro \
  process-knowledge-mcp
```

`localhost` inside the container is the container itself, so it never reaches a
Qdrant on your machine. Use `host.docker.internal` for a host-published Qdrant
(Docker Desktop defines it; the `--add-host` line defines it on Linux), or the
Qdrant container's name when both share a user-defined network (create one with
`docker network create pk-net` and start Qdrant with `--network pk-net --name qdrant`).
Container names do not resolve on Docker's default bridge network.

The image:

- is based on `python:3.12-slim` (the version `requirements.lock.txt` is resolved for),
- pre-downloads the embedding model at build time (first request does not hang),
- runs as a **non-root** user (`appuser`, UID 10001),
- defaults `QDRANT_URL` to `http://qdrant:6333` (override for your network).

Mount your knowledge YAML root read-only at `/knowledge` so the schema
(`/knowledge/_schema.yaml`) is available to `process_validate`. The server never
writes to this mount.

### Verify the container runs as non-root

```bash
docker run --rm --entrypoint sh process-knowledge-mcp -c 'id -un'
# -> appuser
```

## Verifying the install (CLI test mode)

`server.py` accepts a one-shot CLI subcommand (`query`, `lookup`, `validate`)
for smoke-testing without an MCP host. These call the same code paths as the
MCP tools:

```bash
python server.py query  '{"query":"docker security","limit":3}'
python server.py lookup '{"id":"SEC-CIS-001"}'
python server.py validate '{"candidate":{"id":"DEV-NEW-001","knowledge_type":"rule","name":"x","condition":"y","action":"z","domain":"development.testing","source":"manual","effective_date":"2026-05-01","status":"active"},"target_domain":"development"}'
```

If Qdrant is unreachable, `query`/`lookup` return a typed
`{"error":"backend_unavailable"}` response rather than a stack trace.
`validate` still performs schema checks even with the backend down (duplicate
detection is skipped, and the server logs `duplicate check skipped: <exception
class>`).

## Registering with an MCP host

Add one of the following to your host's MCP config (e.g. `mcp.json`).

**Via Docker (one container per host session):**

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

**Direct stdio:**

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

See [ADMINISTRATOR.md](ADMINISTRATOR.md) for the full environment-variable
reference and operational guidance.

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
