# Security Policy

This document describes how to report security vulnerabilities in
**bulletproof-process-knowledge-mcp** and the response commitments of the
maintainers.

## Supported Versions

| Version Range | Supported |
|---------------|-----------|
| `1.0.x` (current release line) | Yes — receives security fixes |
| Any pre-release / branch builds | No — use only for testing |

When a new minor or major release ships, the previous minor remains supported
for 90 days for security fixes only.

## Reporting a Vulnerability

**Please do NOT open a public GitHub issue for security vulnerabilities.**
Public disclosure before a fix is available puts users at risk.

Report privately via a GitHub security advisory on this repository
(**Security** tab → **Report a vulnerability**).

If you are running a deployment operated by someone else, report to that
operator's security contact as well.

Include:

1. **Affected component** — e.g. `process_query`, `process_lookup`,
   `process_validate`, the audit emitter, or `ingest.py`
2. **Vulnerability class** — e.g. injection, information disclosure,
   denial of service
3. **Impact** — what an adversary can achieve
4. **Reproduction steps** — a minimal proof of concept
5. **Affected version(s)** — git SHA or release tag
6. **Suggested mitigation** (optional)

### Response Targets

| Stage | Target |
|-------|--------|
| Acknowledge receipt | 3 business days |
| Initial severity assessment | 7 business days |
| Fix or documented mitigation for High/Critical | 30 days |
| Public advisory after fix ships | 7 days |

We ask that you allow 90 days before public disclosure, or until a fix ships,
whichever comes first.

## Security Model

### Trust boundaries

- **No caller authentication.** The server speaks MCP over stdio and trusts the
  process that launched it. It performs no authentication or authorization of
  MCP callers. Do not expose it directly to an untrusted network; secure the
  host and transport boundary at the deployment layer.
- **Read-only against Qdrant.** `server.py` never writes to the collection. All
  writes go through `ingest.py`, which is run deliberately by an operator.
  Anyone who can run `ingest.py` with your `QDRANT_API_KEY` can rewrite or
  delete your knowledge corpus — `--recreate` drops the collection.
- **Knowledge records are trusted content.** The server returns record bodies
  verbatim to the MCP host, which typically feeds them to a language model.
  Treat write access to your knowledge YAML as equivalent to influence over
  model behaviour, and review changes accordingly.

### Audit bus caveat

When `AUDIT_BUS_URL` is set, every tool invocation POSTs an event whose
`arguments` field echoes the raw tool input. If callers pass sensitive text in
`query` or `candidate`, that text reaches the audit sink. Point `AUDIT_BUS_URL`
only at a trusted destination. Delivery is best-effort and synchronous: each
tool call waits for the POST, up to a 2-second connect timeout plus a 2-second
read timeout, before it returns. A failure never fails a tool response; it is
logged as `audit event for <tool> not sent: <exception class>`.

### Secrets

`QDRANT_API_KEY` is read from the environment and never logged. Supply it via
your MCP host configuration or container environment, not on the command line,
or as a mounted secret file named by `QDRANT_API_KEY_FILE`. No component of
that path may be a symbolic link or `..`: each directory is opened in turn
with `O_DIRECTORY | O_NOFOLLOW` relative to the one before, and the file,
relative to its directory, once with `O_NOFOLLOW` and `O_NONBLOCK`. It is refused unless it is a
regular file of at most 4096 bytes with no permission bit for other users and
no group write (group read is allowed). Setting both variables is an error.
Errors name the variable and path, never the value. Details:
[ADMINISTRATOR.md](docs/ADMINISTRATOR.md#credentials-from-files).

A request carrying the key never follows a redirect. A key from
`QDRANT_API_KEY_FILE` is sent only to the hosts in
`QDRANT_API_KEY_ALLOWED_HOSTS` (default `localhost`, `127.0.0.1`, `::1`,
`qdrant`), and over plain http never through a proxy; setting that variable
binds a key from `QDRANT_API_KEY` too. A `QDRANT_URL` outside the list stops
the server and `ingest.py` at start, and nothing is sent. Details:
[ADMINISTRATOR.md](docs/ADMINISTRATOR.md#where-the-key-may-be-sent).

### Embedding model supply chain

By default `fastembed` downloads the model from Hugging Face on first use, at
the repository's current revision, with no pinned digest. For a pinned,
offline model, `fetch_model.py --dest DIR`
downloads it at image build time and checks every file against the SHA-256
digests in the committed `model-manifest.json` (a specific commit of the
Hugging Face repository); `fetch_model.py --verify DIR` re-checks the
directory, and `EMBEDDING_MODEL_DIR=DIR` makes the server and `ingest.py` load
it without any network request.

### Existing hardening

- **Input validation** — all tool inputs pass through Pydantic models with
  length and range bounds (`query` ≤ 2000 chars, `limit` 1–50, `candidate`
  ≤ 50,000 chars as JSON).
- **Error sanitization** — internal exceptions become typed error responses
  (`backend_unavailable`, or `internal_error` for anything unexpected);
  backend error messages and stack traces are logged server-side, never
  returned to the caller.
- **Non-root container** — the Docker image runs as `appuser` (UID 10001).
- **Graceful degradation** — if Qdrant is unreachable, `process_validate` still
  performs schema validation and simply returns no duplicate suggestions. This
  behaviour is covered by the offline test suite.

### Not in scope

- The security of Qdrant itself, or of the embedding model you configure
  (served via `fastembed`/ONNX runtime). Report those upstream.
- Correctness or trustworthiness of the knowledge records you ingest.

## Security Practices in This Repository

- Direct dependencies are exact-pinned (`==`) in `requirements.txt`, and the
  full tree is hash-locked in `requirements.lock.txt`; the direct dependency
  inventory with license data is documented in [`docs/SBOM.md`](docs/SBOM.md).
- CI runs the offline test suite on every push and pull request to `main` and
  blocks on failure.
- GitHub Actions are pinned to full commit SHAs.
- No credentials or environment-specific endpoints are committed.
