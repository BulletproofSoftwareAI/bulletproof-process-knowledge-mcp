# Executive Briefing: bulletproof-process-knowledge-mcp 1.0.6

This document describes bulletproof-process-knowledge-mcp 1.0.6 in Bulletproof suite v1.0.0, released 2026-11-28, public at github.com/BulletproofSoftwareAI/bulletproof-process-knowledge-mcp, open for anyone to install.

---

## Executive Summary

**bulletproof-process-knowledge-mcp** is a dedicated Model Context Protocol (MCP) server published by **Bulletproof Software**. It provides read-only search, lookup, and candidate validation services over a curated process knowledge corpus stored in a Qdrant vector collection (`process_knowledge`). Operating exclusively via the MCP standard **stdio** transport, the server connects MCP-compliant hosts (such as Claude Desktop and Claude Code) to enterprise operational knowledge—including rules, standard operating procedures (SOPs), decision trees, and edge cases.

The server enforces a strict separation of concerns: it is intentionally **read-and-validate only**, containing no internal write paths. System population and collection provisioning are performed out-of-band using the companion script `ingest.py`. 

### Core Value Propositions & Technical Highlights

* **Zero-Trust Input & Data Safety**: All incoming tool inputs are validated via Pydantic models with strict character and range limits. Unexpected internal exceptions return sanitized, typed error codes (e.g., `internal_error`, `backend_unavailable`), preventing detailed stack traces or backend exceptions from leaking to MCP callers.
* **Streamlined Machine Learning Footprint**: The embedding engine uses `fastembed` running on the ONNX runtime (`all-MiniLM-L6-v2`, 384 dimensions) instead of `sentence-transformers` and PyTorch. This design choice eliminated 13 unfixable PyTorch/transformers vulnerabilities, reduced the total dependency tree from 71 to 55 packages, avoided a 2 GB PyTorch download, and maintained mathematical equivalence (cosine similarity 1.00000000) with existing vector collections.
* **Air-Gapped & Offline Readiness**: The system supports execution in isolated environments using `EMBEDDING_MODEL_DIR`. `fetch_model.py` downloads, verifies SHA-256 digests, and installs model files at build time under atomic rename semantics.
* **Hardened Credential Management**: The optional Qdrant API key can be mounted via `QDRANT_API_KEY_FILE` using strict POSIX file-descriptor checks (`O_NOFOLLOW`, `O_NONBLOCK`, `O_DIRECTORY`, `openat`). Symbolic links anywhere in the key's directory path are rejected. Furthermore, outbound requests carrying credentials enforce `allow_redirects=False` and restrict destination hosts through `QDRANT_API_KEY_ALLOWED_HOSTS`.

---

## Detailed Analysis of Key Themes

### 1. System Architecture & Operational Design

The server sits between an MCP host and a Qdrant vector database instance. Communication between the MCP host and `server.py` takes place over standard input/output (stdio) using JSON-RPC, while backend queries to Qdrant use stateless HTTP REST calls (`/points/search`, `/points/scroll`, `/points/{id}`).

```
+------------------+   MCP (stdio)   +-------------------------------+   HTTP REST   +----------------+
|  MCP Host        | --------------> | bulletproof-process-knowledge | ------------> | Qdrant Engine  |
|  (Claude, etc.)  | <-------------- | server (server.py)            | <------------ | (:6333 REST)   |
+------------------+   Tool Results  +-------------------------------+   Search/     +----------------+
                                                     |                   Scroll
                                                     | Optional POST (Best-Effort)
                                                     v
                                             +---------------+
                                             | Audit Bus     | (AUDIT_BUS_URL)
                                             +---------------+
```

The system operates across three distinct tools:

| Tool Name | Core Functionality | Primary Arguments | Response Characteristics |
| :--- | :--- | :--- | :--- |
| `process_query` | Semantic vector search over process knowledge. | `query` (1–2000 chars), `domain` (optional filter), `limit` (1–50, default 5) | Top-K matches ranked by cosine similarity score. |
| `process_lookup` | Retrieval of a specific record by human ID. | `id` (1–200 chars), `domain` (optional hint) | Fast path via deterministic UUID5 lookup if dotted domain is supplied; authoritative scroll filter fallback. |
| `process_validate` | Pre-ingestion schema validation and duplicate detection. | `candidate` (object, ≤50k chars JSON), `target_domain` (1–200 chars) | Returns `valid` boolean, error list, inferred `knowledge_type`, and advisory duplicate/domain mismatch suggestions. |

### 2. Knowledge Model & Deterministic Addressing

Records are organized under four explicit knowledge types, each identified by structural heuristics when the explicit `knowledge_type` field is omitted:

1. **Rule**: Identified by the presence of both `condition` and `action` fields.
2. **Standard Operating Procedure (SOP)**: Identified by a `steps` list.
3. **Decision Tree**: Identified by a `root` object.
4. **Edge Case**: Identified by the presence of `scenario`, `standard_behavior`, and `exception` fields.

All records belong to dotted domain namespaces (e.g., `security.cis_controls`, `development.testing`). To ensure alignment between the out-of-band ingester (`ingest.py`) and the read-only server (`server.py`), point IDs in Qdrant are generated deterministically as UUID5 hashes:

$$\text{Point ID} = \text{UUID5}(\text{Namespace UUID } \texttt{c0c0c0c0-c0c0-c0c0-c0c0-c0c0c0c0c0c0}, \text{"process\_knowledge://\{domain\}/\{id\}"})$$

Because IDs are deterministic, re-ingesting modified source YAML files updates records in place without duplicating database entries.

### 3. Security Architecture & Safety Properties

The implementation incorporates security controls across input processing, secret management, containerization, and network transit:

* **Strict Input Bounds & Type Checking**: Pydantic validates all arguments. In `process_validate`, non-string values for `domain` or `knowledge_type` (such as numbers, booleans, arrays, or explicit `null` values) are rejected immediately as validation errors rather than silently evaluating to false or falling back to type aliases.
* **Hardened File Secret Resolution**: `QDRANT_API_KEY_FILE` prohibits symbolic links across every component of the file path from `/` down. Using `openat` with `O_DIRECTORY | O_NOFOLLOW` prevents time-of-check to time-of-use (TOCTOU) symlink attacks. The target file must be regular, $\le 4096$ bytes, group/other-unwritable (permissions like `0400`, `0440`, `0600`, `0640`), and contain printable ASCII.
* **Restricted Key Transit & Redirect Refusal**: Any HTTP request carrying a Qdrant API key sets `allow_redirects=False`. Receiving an HTTP 3xx status raises a `QdrantRedirectRefused` error, preventing credential leakage to redirect targets. Under `QDRANT_API_KEY_ALLOWED_HOSTS`, key delivery is constrained to explicitly approved hosts (defaulting for key files to `localhost`, `127.0.0.1`, `::1`, and `qdrant`). Plain HTTP requests to host-checked destinations bypass local system proxies to avoid cleartext transmission to proxy servers.
* **Error Message Sanitization**: Unexpected errors return `internal_error`, logging the stack trace server-side. Backend Qdrant failures return `backend_unavailable` with no exception detail exposed to the caller.
* **Non-Root Container Environment**: The published Docker container builds on `python:3.12-slim`, strips build tools and `pip` from the final image, and runs as non-root `appuser` (UID 10001).

### 4. Offline Operation & Model Verification

For isolated or air-gapped container deployments, embedding model downloads from Hugging Face can be eliminated by specifying `EMBEDDING_MODEL_DIR`.

```
                    fetch_model.py Workflow
                    -----------------------
+-----------------------+      Download & Digest Check     +-----------------------+
|  model-manifest.json  | -------------------------------> | Temporary Staging Dir |
| (5 files, ~86.9 MiB)  |                                  | (.DIR.partial-XXXXXX) |
+-----------------------+                                  +-----------------------+
                                                                       |
                                                           Atomic No-Replace Rename
                                                           & Parent fsync
                                                                       v
                                                           +-----------------------+
                                                           | Target Model Dir      |
                                                           | (EMBEDDING_MODEL_DIR) |
                                                           +-----------------------+
```

1. **Build-Time Fetching**: `fetch_model.py --dest DIR` fetches model files into a local staging directory (`.DIR.partial-XXXXXXXX`), enforcing HTTPS redirects and validating file sizes and SHA-256 digests against `model-manifest.json` (which pins `sentence-transformers/all-MiniLM-L6-v2` to commit `d13954661f83248295ba75c1ed411eef3b7b936e` of `Qdrant/all-MiniLM-L6-v2-onnx`, total 91,102,036 bytes across 5 files).
2. **Atomic Verification & Publish**: Staging files are set read-only (`0444` files, `0555` directories) and renamed atomically using `renameat2` (`RENAME_NOREPLACE`) on Linux or `renamex_np` (`RENAME_EXCL`) on macOS, followed by an `fsync` of the parent directory.
3. **Startup Verification**: At server startup, running `python -I /app/fetch_model.py --verify "$EMBEDDING_MODEL_DIR"` ensures that the directory contains regular files with matching sizes and SHA-256 hashes, failing (exit code 1) if extra or group/world-writable files exist.

### 5. Deployment & Configuration Reference

System behavior is managed through environment variables set at launch:

| Environment Variable | Default Value | Purpose / Operational Guidance |
| :--- | :--- | :--- |
| `QDRANT_URL` | `http://localhost:6333` | REST endpoint for Qdrant (Docker image defaults to `http://qdrant:6333`). |
| `QDRANT_API_KEY` | *(none)* | Plaintext API key sent in the `api-key` header. |
| `QDRANT_API_KEY_FILE` | *(none)* | Path to secure file containing the Qdrant API key (mutually exclusive with `QDRANT_API_KEY`). |
| `QDRANT_API_KEY_ALLOWED_HOSTS` | *(none)* | Comma- or space-separated allowed destination hosts for the API key. |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Fastembed model identifier (384 dimensions). |
| `EMBEDDING_MODEL_DIR` | *(none)* | Absolute local path to pre-fetched offline embedding model directory. |
| `SCHEMA_PATH` | `/knowledge/_schema.yaml` | Path to YAML validation schema used by `process_validate`. |
| `KNOWLEDGE_ROOT` | `examples/knowledge` | Knowledge root directory default (used exclusively by `ingest.py`). |
| `AUDIT_BUS_URL` | *(none)* | Optional HTTP POST endpoint for logging tool call audit events. |
| `DUPLICATE_THRESHOLD` | `0.85` | Cosine similarity threshold for duplicate detection in `process_validate`. |

#### Ingestion Workflow (`ingest.py`)

```bash
# 1. Preview changes without contacting external endpoints or writing to Qdrant
python ingest.py --knowledge-root examples/knowledge --dry-run

# 2. Ingest schema and populate Qdrant collection (creates payload indexes on id and domain)
python ingest.py --knowledge-root examples/knowledge

# 3. Force rebuild of the collection from scratch
python ingest.py --knowledge-root examples/knowledge --recreate
```

#### MCP Host Configuration Examples

*Standard I/O Direct Execution:*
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

*Containerized Execution via Docker:*
```json
{
  "process-knowledge": {
    "command": "docker",
    "args": [
      "run", "--rm", "-i",
      "--add-host=host.docker.internal:host-gateway",
      "-e", "QDRANT_URL=http://host.docker.internal:6333",
      "-e", "QDRANT_API_KEY",
      "-v", "/path/to/knowledge:/knowledge:ro",
      "process-knowledge-mcp"
    ]
  }
}
```

### 6. Evolution & What is New in Version 1.0.6

Version 1.0.6 (released in Bulletproof suite v1.0.0) introduces targeted security hardening against information disclosure in server logs:

* **Vector Store Exception Handling**: In `process_validate`, when vector search fails during duplicate detection, the server logs `duplicate check skipped: <exception class>`. This fixes a previous `except Exception: pass` block while ensuring the exception message (which could contain internal URLs or connection parameters) is omitted. Duplicate detection remains non-fatal to validation.
* **Audit Bus Post Failure Logging**: Failed audit bus POST attempts now log `audit event for <tool> not sent`.
* **Log Sanitization Compliance**: Both logging updates enforce logging *only* the exception class name and never the exception string itself, resolving Code Hardener scan findings for `ruff S110` / `bandit B110` at `server.py:631` and `:780`.

#### Summary Version History Highlights

```
+-----------------------------------------------------------------------------------+
|  v1.0.1  | Hash-locked dependencies (55 packages); fastembed migration.           |
+----------+------------------------------------------------------------------------+
|  v1.0.2  | Payload indexing error handling; bounded validation candidate size.    |
+----------+------------------------------------------------------------------------+
|  v1.0.3  | Strict type checking for domain/knowledge_type in process_validate.   |
+----------+------------------------------------------------------------------------+
|  v1.0.4  | Sanitized backend error responses; pinned Docker base image by digest. |
+----------+------------------------------------------------------------------------+
|  v1.0.5  | QDRANT_API_KEY_FILE path checks; QDRANT_API_KEY_ALLOWED_HOSTS;         |
|          | EMBEDDING_MODEL_DIR for offline operations; fetch_model.py script.    |
+----------+------------------------------------------------------------------------+
|  v1.0.6  | Exception class logging for audit and vector store failures.           |
+-----------------------------------------------------------------------------------+
```

---

## Important Quotes with Context

### 1. On Server Read-Only Safety Guarantees
> **Context**: From `docs/OVERVIEW.md`, explaining the server's architectural boundary and operational model.

> "There is no write tool. This server is **read-and-validate only** — it never mutates the collection. This repository's ingest.py is the writer, run deliberately by an operator; the server is the query/guard surface in front of the collection."

### 2. On Eliminating PyTorch Vulnerabilities via Fastembed
> **Context**: From `docs/SBOM.md`, documenting the technical rationale for replacing `sentence-transformers` with `fastembed`.

> "Embeddings previously came from sentence-transformers, which pulls in torch and transformers. That stack carried 13 vulnerabilities (8 HIGH / 5 MEDIUM) with no fix available at any version... fastembed serves the same model on ONNX runtime with no torch in its dependency tree, which removes all 13 findings. Vector output is unchanged..."

### 3. On Strict Security for File-Based Credentials
> **Context**: From `docs/ADMINISTRATOR.md`, describing filesystem security checks enforced when reading secrets via `QDRANT_API_KEY_FILE`.

> "No symbolic link anywhere in QDRANT_API_KEY_FILE's path... A relative path is taken from the working directory; the path is not resolved: . and empty components are ignored and a .. component is refused. Each directory is opened in turn, relative to the one before, with O_DIRECTORY | O_NOFOLLOW... A refusal names the variable and the component that is a link... never the content."

### 4. On Safe Key Transit and Redirect Refusal
> **Context**: From `docs/ADMINISTRATOR.md`, explaining how Qdrant API key credentials are protected during network requests.

> "A request carrying the key never follows a redirect, whatever the key's source: it is sent with allow_redirects=False, and a 3xx answer is an error (QdrantRedirectRefused...)... Point QDRANT_URL at the address Qdrant itself answers on. A request with no key follows redirects as before."

### 5. On Error Sanitization for Backend Failures
> **Context**: From `docs/HOW-TO-USE.md`, describing the caller-facing error contract when backend storage issues occur.

> "Internal exceptions are converted to typed error responses (internal_error for anything unexpected). Backend error messages are truncated to 200 characters; stack traces are logged server-side, never returned to the caller."

---

## Actionable Insights & Operational Guidance

### Operational Checklist for Deployment

```
[ ] 1. ENVIRONMENT ISOLATION
       - Ensure Python 3.12 is used.
       - Install using strict hash verification: `pip install -r requirements.lock.txt`.

[ ] 2. CREDENTIAL HARDENING
       - If using Kubernetes, mount Qdrant API key using `subPath` to avoid directory symlinks (`..data`).
       - Apply permissions `0400` or `0440` to secret files.
       - Restrict API key hosts using `QDRANT_API_KEY_ALLOWED_HOSTS`.

[ ] 3. AIR-GAPPED MODEL STAGING
       - Execute `python -I /app/fetch_model.py --dest /opt/model` at build time.
       - Set `EMBEDDING_MODEL_DIR=/opt/model`.
       - Execute `python -I /app/fetch_model.py --verify "$EMBEDDING_MODEL_DIR"` at startup.
       - Ensure `/opt/model` is non-writable by `appuser` (UID 10001).

[ ] 4. COLLECTION PROVISIONING
       - Run `python ingest.py --knowledge-root /path/to/yaml` to populate Qdrant.
       - Verify point IDs generate deterministically.
       - Confirm keyword payload indexes exist for `id` and `domain`.

[ ] 5. AUDIT BUS & LOGGING INTEGRATION
       - Point `AUDIT_BUS_URL` to an internal HTTPS audit endpoint.
       - Monitor stderr logs for `duplicate check skipped: <exception class>` or backend failures.
```

### Key Considerations by System Role

#### For System Administrators
* **Prevent Symlink Failures**: On macOS, paths starting with `/tmp` or `/var` are symlinks into `/private`. Use explicit canonical paths (e.g., `/private/tmp/qdrant-key`).
* **Configure Host Gateways in Docker**: When running Qdrant on a host machine and the MCP server inside Docker, specify `--add-host=host.docker.internal:host-gateway` and set `QDRANT_URL=http://host.docker.internal:6333`.

#### For Knowledge Authors
* **Validate Knowledge Structures**: Use CLI test mode to test schema compliance before committing records:
  ```bash
  python server.py validate '{"candidate":{"id":"DEV-001","knowledge_type":"rule","name":"Unit Testing","condition":"Code written","action":"Add tests","domain":"development.testing","source":"manual","effective_date":"2026-05-01","status":"active"},"target_domain":"development"}'
  ```
* **Understand Duplicate Scores**: `process_validate` reports duplicate candidates scoring $\ge 0.85$ cosine similarity. Duplicate warnings are advisory and do not invalidate candidates (`valid: true`).

#### For Security Engineers
* **Audit Network Paths**: `qdrant_request()` enforces host validation and redirect refusal on all outgoing vector search calls.
* **Audit Event Payload Awareness**: Setting `AUDIT_BUS_URL` sends raw input arguments to the specified endpoint. Ensure the audit receiver is secured appropriately.