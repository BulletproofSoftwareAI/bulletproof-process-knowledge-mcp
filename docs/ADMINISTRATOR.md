# Administrator guide

Operational reference for running `bulletproof-process-knowledge-mcp`:
configuration, the audit hook, and troubleshooting.

## Configuration (environment variables)

All configuration is via environment variables, read once into the `Config`
class at import time (`server.py`).

| Env var | Default | Purpose |
|---------|---------|---------|
| `QDRANT_URL` | `http://localhost:6333` | Qdrant HTTP REST base URL. (The Docker image overrides this to `http://qdrant:6333`.) |
| `QDRANT_API_KEY` | _(none)_ | Sent as the `api-key` header on every Qdrant request when set. |
| `QDRANT_API_KEY_FILE` | _(none)_ | Read the key from this file instead of `QDRANT_API_KEY`; setting both is an error. See [Credentials from files](#credentials-from-files). |
| `QDRANT_API_KEY_ALLOWED_HOSTS` | _(none)_ | The only hosts the key is sent to. Unset: `localhost`, `127.0.0.1`, `::1` and `qdrant` for a key from `QDRANT_API_KEY_FILE`; no host check for a key from `QDRANT_API_KEY`. See [Where the key may be sent](#where-the-key-may-be-sent). |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Model served by `fastembed` (ONNX) to embed queries, 384-dim. The value is the HuggingFace model identifier and is unchanged from the previous sentence-transformers implementation — existing collections stay compatible. `ingest.py` measures the vector size from the model when it creates the collection; the server and `ingest.py` must use the same model. |
| `EMBEDDING_MODEL_DIR` | _(none)_ | Absolute path of a directory holding the `EMBEDDING_MODEL` files. When set, the model is loaded from it and never downloaded; a missing or incomplete directory stops the server at start. See [Running with no network](#running-with-no-network). |
| `SCHEMA_PATH` | `/knowledge/_schema.yaml` | YAML schema used by `process_validate`. |
| `KNOWLEDGE_ROOT` | `examples/knowledge` | Read by `ingest.py` only, as the default for `--knowledge-root`. The server ignores it. |
| `AUDIT_BUS_URL` | _(none)_ | If set, tool invocations are POSTed here as audit events. |
| `DUPLICATE_THRESHOLD` | `0.85` | Cosine score at/above which `process_validate` flags a potential duplicate. |

> `:6333` is Qdrant's default HTTP REST port (`:6334` is its gRPC port, which
> this server does not use). Set `QDRANT_URL` explicitly for your environment
> rather than relying on the default.

## The `process_knowledge` collection

The server assumes an existing Qdrant collection named **`process_knowledge`**
holding 384-dimension vectors (matching `all-MiniLM-L6-v2`). Each point's
payload is expected to carry at least:

- `id` — the human-facing record id (authoritative for `process_lookup`)
- `domain` — dotted domain string (e.g. `security.cis_controls`)
- `knowledge_type`, `name`, `status`, `tags`, `source_file`, `record`

Point IDs are deterministic UUID5 values from
`process_knowledge://{domain}/{record_id}`, using the namespace UUID
`c0c0c0c0-c0c0-c0c0-c0c0-c0c0c0c0c0c0`.

**This server never writes to the collection.** Provisioning and population are
handled by [`ingest.py`](../ingest.py) in this repository, which creates the
collection with the expected vector configuration (the model's dimension, 384
for the default model; Cosine), adds keyword payload indexes on `id` and
`domain` (a failed index stops the run with an error), and upserts records
from YAML:

```bash
python ingest.py --knowledge-root examples/knowledge --dry-run   # plan only
python ingest.py --knowledge-root examples/knowledge             # write
python ingest.py --knowledge-root examples/knowledge --recreate  # rebuild
```

Because point ids are deterministic, re-ingesting an unchanged `{domain}/{id}`
updates that record in place rather than duplicating it. A worked sample corpus
and schema live in [`examples/knowledge/`](../examples/knowledge/). The
offline test suite asserts that `ingest.py` derives point ids identically to
this server, so the two cannot silently drift apart.

## Running with no network

By default `fastembed` downloads the embedding model from Hugging Face on
first use and caches it (in `FASTEMBED_CACHE_PATH`, else `fastembed_cache` in
the system temp directory). For a container with no internet access, ship the
model in the image instead and point `EMBEDDING_MODEL_DIR` at it.

### Fetch the model at image build time

[`fetch_model.py`](../fetch_model.py) downloads exactly the files listed in
[`model-manifest.json`](../model-manifest.json) and checks each one's size and
SHA-256 against it. The committed manifest pins
`sentence-transformers/all-MiniLM-L6-v2` to commit
`d13954661f83248295ba75c1ed411eef3b7b936e` of `Qdrant/all-MiniLM-L6-v2-onnx`:

| File | Bytes |
|------|------:|
| `config.json` | 650 |
| `model.onnx` | 90,387,630 |
| `special_tokens_map.json` | 695 |
| `tokenizer.json` | 711,649 |
| `tokenizer_config.json` | 1,412 |
| **Total** | **91,102,036 (86.9 MiB)** |

```dockerfile
COPY fetch_model.py model-manifest.json /app/
RUN python -I /app/fetch_model.py --dest /opt/model
ENV EMBEDDING_MODEL_DIR=/opt/model
```

`--dest DIR` downloads into a staging directory beside `DIR`
(`.DIR.partial-XXXXXXXX`), refuses any file whose size or digest differs
(a download larger than the manifest says is cut off), follows redirects
itself and refuses any hop that is not https (at most 5 hops), makes the result read-only (files `0444`, directory `0555`) and
only then renames it to `DIR`, atomically and never replacing anything there
(`renameat2` with `RENAME_NOREPLACE` on Linux, `renamex_np` with `RENAME_EXCL`
on macOS), and fsyncs the parent; on failure nothing is left behind.

It is safe to run again:

- **`DIR` exists:** nothing is fetched or written. It is verified against the
  manifest as `--verify` does; exit 0 (`already there: ...`) when it matches,
  exit 1 when it does not, naming each difference and leaving `DIR` as it is.
  Remove it yourself to fetch again; it is never overwritten or repaired.
- **A run was killed:** the next run removes the staging it left:
  only entries in `DIR`'s parent named exactly `.DIR.partial-` plus the eight
  characters `tempfile` appends, that are real directories (not symbolic
  links) and belong to the user running the tool. Anything else is left alone.
  A kill after the rename leaves a complete `DIR`, which the rerun verifies.
- **Two runs at once:** each run holds an exclusive `flock` on `DIR`'s parent;
  a second run into the same directory exits 1 (`another fetch_model.py run is
  using ...`) instead of touching the first one's staging.

`--verify` stays read-only and removes nothing. `--generate-manifest FILE`
follows the same rules beside `FILE` (`.FILE.partial-*` download staging,
`.FILE.tmp-*` for the atomically replaced manifest) and no longer uses the
system temporary directory. It sends no
credentials: no Hugging Face token, and `~/.netrc` is never consulted. The
only environment settings it honours are `HTTPS_PROXY` and
`REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE`.

### Verify at start

The server itself only checks that the model files are present, not their
digests. A deployment that sets `EMBEDDING_MODEL_DIR` must therefore run

```bash
python -I /app/fetch_model.py --verify "$EMBEDDING_MODEL_DIR"
```

at every start, and after copying the directory anywhere, and must not start
the server unless it exits 0. The directory and its files
must not be writable by the service user (the user the server runs as): otherwise the
service itself could change the model after it was verified. `fetch_model.py
--dest` leaves them read-only (`0444`/`0555`); keep them owned by root (or
another user) when building the image. The repo's `Dockerfile` copies
`fetch_model.py` and `model-manifest.json` into `/app/`, owned by root, so the
command is available in that image.

Exit status 0 only when the directory holds exactly the manifest's files —
regular files, not symlinks, and neither they nor the directory group- or
other-writable — with matching sizes and SHA-256 digests. Any extra entry
(hidden files and subdirectories included), missing file or mismatch prints
one line per problem to stderr and exits 1; an invalid manifest exits 2. `--verify` uses the standard library only. It reads all
87 MiB, so it costs a fraction of a second to a few seconds at start.

### What the server checks itself

With `EMBEDDING_MODEL_DIR` set, the server and `ingest.py`:

- require an absolute path to a real directory (not a symlink) holding the
  model file `fastembed` names for `EMBEDDING_MODEL` plus `config.json`,
  `special_tokens_map.json`, `tokenizer.json` and `tokenizer_config.json`, as
  non-empty regular files. They check presence, not digests; digests are
  `--verify`'s job;
- load the model with `fastembed`'s own `specific_model_path`, which skips the
  download step entirely, with `local_files_only=True`, and with the directory
  as `cache_dir`, so `fastembed` creates no cache directory of its own;
- set `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1` before importing
  `fastembed`, as defence in depth (and switch the `huggingface_hub` constants
  if it was already imported, since it reads them once at import).

The server loads the model at start, so a missing, incomplete or unloadable
directory logs `configuration error: EMBEDDING_MODEL_DIR: ...` and exits with
status 2 before it serves. `ingest.py` does the same before its first Qdrant
request; `--dry-run` does not load the model. `EMBEDDING_MODEL` must name the
model whose files are in the directory.

### Read-only root filesystem

With `EMBEDDING_MODEL_DIR` set, the stdio server needs no writable path: it
was run with `docker run --read-only --network none --cap-drop ALL` and
answered `initialize`, `tools/list` and `process_query` (which embedded the
query and then reported `backend_unavailable`, as there was no Qdrant to
reach). Python skips writing bytecode caches when it cannot.

Without `EMBEDDING_MODEL_DIR`, a read-only root fails at the first embed with
`No usable temporary directory found`: `fastembed` creates its cache under the
system temp directory. Point `FASTEMBED_CACHE_PATH` (and, for anything else
that uses `tempfile`, `TMPDIR`) at a writable volume in that case.
`huggingface_hub` would also write under `HF_HOME` (default
`~/.cache/huggingface`) when it downloads.

## Credentials from files

`QDRANT_API_KEY` is the only credential the server and `ingest.py` read. To
supply it as a mounted secret, set `QDRANT_API_KEY_FILE` to the file's path
instead. The file is opened once, with `O_NOFOLLOW` and `O_NONBLOCK`, and
checked on the open descriptor; it must be:

- reached with **no symbolic link anywhere in the path**, the file itself and
  every directory above it, from `/` down. A relative path is taken from the
  working directory; the path is not resolved: `.` and empty components are
  ignored and a `..` component is refused. Each directory is opened in turn,
  relative to the one before, with `O_DIRECTORY | O_NOFOLLOW` (`openat(2)`), so
  the process must be able to open every directory on the path, and the file
  is opened relative to its directory. A refusal names the variable and the
  component that is a link, e.g. `QDRANT_API_KEY_FILE: /tmp is a symbolic link;
  no part of a secret file's path may be one (give the real path)`, never the
  content. A platform without `O_NOFOLLOW`, `O_NONBLOCK`, `O_DIRECTORY` or
  `openat` refuses `QDRANT_API_KEY_FILE`. The rules and their case table
  (`tests/fixtures/secret-file-paths.json`) are bulletproof-memory's;
- a regular file, not a FIFO or directory;
- at most 4096 bytes;
- inaccessible to other users (no bit of `0o007`) and not group- or
  other-writable (no bit of `0o022`). Group read is allowed, so `0400`,
  `0440`, `0600` and `0640` all work and a secret can be shared through a group;
- one line of printable ASCII: one trailing newline (LF or CRLF) is stripped,
  and the rest must have no control characters, no byte order mark or other
  non-ASCII character, and no surrounding spaces.

Setting both `QDRANT_API_KEY` and `QDRANT_API_KEY_FILE` is an error; an empty
value counts as unset for either. A platform without `O_NOFOLLOW` is refused.
Any problem logs `configuration error: QDRANT_API_KEY_FILE: ...` and the
server exits with status 2 at start (`ingest.py` returns 2, `--dry-run`
included); a request attempted anyway fails instead of going out without the
key. Messages name the variable and the path, never the value.

**Platform links.** On macOS, `/tmp`, `/var` and `/etc` are symbolic links
into `/private`, so `/tmp/qdrant-key` is refused. Give the real path:
`/private/tmp/qdrant-key` (`realpath` or `pwd -P` prints it). Docker and
Compose secrets (`/run/secrets/<name>`) are regular files in a real directory
and work as they are.

**Kubernetes Secret volumes** publish each key as a link (`<mount>/<key>` →
`..data/<key>`, and `..data` → a timestamped directory), so `<mount>/<key>`
and `<mount>/..data/<key>` are both refused. Supported ways:

- mount the key as a single file with `subPath` (`mountPath:
  /run/secrets/qdrant-api-key`, `subPath: qdrant-api-key`). It is then a
  regular file. Kubernetes does not update a `subPath` mount when the Secret
  changes, so restart the pod to rotate;
- or copy the key from the volume into an `emptyDir` with an init container,
  `0400`.

Pointing at the timestamped directory behind `..data` works only until the
next update renames it.

## Where the key may be sent

The server and `ingest.py` send the key, as the `api-key` header, only where
these rules allow. Every Qdrant request goes through one function,
`qdrant_request()`, the same in both files.

**Redirects, always.** A request carrying the key never follows a redirect,
whatever the key's source: it is sent with `allow_redirects=False`, and a
`3xx` answer is an error (`QdrantRedirectRefused: Qdrant answered HTTP 307 (a
redirect) ...`). The message names the status, never the target or the key.
The server logs it and returns `backend_unavailable`; `ingest.py` stops. Point
`QDRANT_URL` at the address Qdrant itself answers on. A request with no key
follows redirects as before.

**Which hosts.** `QDRANT_API_KEY_ALLOWED_HOSTS` lists host names or IP literals,
separated by commas or whitespace, compared case-insensitively and exactly
(`[::1]` equals `::1`; `qdrant.` is not `qdrant`; no wildcards, no subnets).

| Key from | `QDRANT_API_KEY_ALLOWED_HOSTS` | The key is sent to |
|----------|--------------------------------|--------------------|
| none | any | nothing is sent; behaviour unchanged |
| `QDRANT_API_KEY` | unset or blank | whatever `QDRANT_URL` names, as before (redirects refused) |
| `QDRANT_API_KEY_FILE` | unset or blank | `localhost`, `127.0.0.1`, `::1`, `qdrant` only |
| either | set | only the hosts it lists; a value of separators alone lists none, so nothing is sent |

The defaults are loopback and `qdrant`, the stack's service name and the host
of the Docker image's own `QDRANT_URL` (`http://qdrant:6333`), so the image and
a local install work with a key file and no other setting. To add a host, list
the defaults you still need with it, for example
`QDRANT_API_KEY_ALLOWED_HOSTS=qdrant,qdrant.internal.example`, or
`host.docker.internal,qdrant` for a host-published Qdrant reached from a
container. A key from plain `QDRANT_API_KEY` is not host-checked by default
because whoever sets the environment holds that key already; set
`QDRANT_API_KEY_ALLOWED_HOSTS` to bind it too.

**What a host-checked key also requires.** `QDRANT_URL` must be `http://` or
`https://`, printable ASCII with no space or backslash, with no user name,
password or `#fragment`; its host is read by both `urllib.parse` and
`urllib3` (the parser `requests` sends with), and the two must agree. Over
plain `http://` the request goes direct: proxies from `HTTP_PROXY`,
`ALL_PROXY`, any other `*_proxy` variable or the system settings are ignored,
because a proxy is not a listed host and would see the key in clear text.
Over `https://` proxies are used as before; the key travels inside TLS to the
listed host.

**Plain http.** Listing a host is the opt-in for sending the key to it over
plain `http://` too. That suits the defaults and a container network such as
the stack's; wherever the path leaves the machine or a private network, use
`https://`.

**Failures.** A `QDRANT_URL` the key may not go to stops the server at start
(`configuration error: the host of QDRANT_URL is not in
QDRANT_API_KEY_ALLOWED_HOSTS ...`, exit 2) and `ingest.py` (return 2,
`--dry-run` included). The messages never contain the URL or the key, and
nothing is sent.

A single-label name such as `qdrant` resolves through Docker's embedded DNS
inside a container, and through your resolver's search domains elsewhere.
Leave it in the list only where that name means your Qdrant.

## Audit events (optional)

When `AUDIT_BUS_URL` is set, every tool call POSTs a JSON event:

```json
{
  "tool": "process_query",
  "arguments": { "...": "raw input args..." },
  "outcome": "ok",
  "detail": { "hits": 3 },
  "service": "process-knowledge-mcp"
}
```

`outcome` is one of: `ok`, `validation_error`, `backend_error`, `not_found`.
The POST is **best-effort and synchronous**: the tool call waits for it, up to
a 2-second connect timeout plus a 2-second read timeout, so a slow or
unreachable bus delays each call by up to about 4 seconds. A failure never
fails the tool response; the server logs `audit event for <tool> not sent:
<exception class>` (the class only, never the message, which could name the
URL). Note that `arguments` echoes the raw tool input; if callers pass
sensitive text in `query`/`candidate`, that text reaches the audit bus. Point
`AUDIT_BUS_URL` only at a trusted sink.

## Security posture

- **Input validation:** all tool inputs pass through Pydantic models with
  length/range bounds (`query` ≤ 2000 chars, `limit` 1–50, `candidate`
  ≤ 50,000 chars as JSON, ids and domains ≤ 200 chars).
- **Error sanitization:** internal exceptions are converted to typed error
  responses (`backend_unavailable`, or `internal_error` for anything
  unexpected). Nothing from an exception is returned to the caller: backend
  error messages and stack traces are logged server-side only.
- **Non-root container:** the Docker image runs as `appuser` (UID 10001).
- **No caller auth:** MCP stdio trusts the launching host. This server performs
  no authentication of MCP callers — do not expose it directly to untrusted
  networks. Secure the transport/host boundary at the deployment layer.
- **Secrets:** `QDRANT_API_KEY` is read from the environment, or from the file
  `QDRANT_API_KEY_FILE` names, and never logged. It never follows a redirect,
  and a key from the file goes only to the hosts in
  `QDRANT_API_KEY_ALLOWED_HOSTS` (see [Where the key may be sent](#where-the-key-may-be-sent)).

## Operations

### Health / smoke check

There is no HTTP health endpoint (stdio transport). Use CLI test mode to confirm
the server can reach Qdrant:

```bash
python server.py query '{"query":"ping","limit":1}'
```

- A `results` array (possibly empty) ⇒ Qdrant reachable and collection present.
- `{"error":"backend_unavailable"}` ⇒ check `QDRANT_URL`, `QDRANT_API_KEY`,
  network, and that the `process_knowledge` collection exists.

### Logs

The server logs to stderr at `INFO` level
(`%(asctime)s %(levelname)s %(message)s`). The embedder load line
(`Loaded embedder: ...`) appears on first embed. Backend failures log a full
traceback server-side via `logger.exception`.

## Troubleshooting

| Symptom | Likely cause | Action |
|---------|--------------|--------|
| `backend_unavailable` on every call | Wrong `QDRANT_URL`, Qdrant down, or missing collection | Verify URL/port; confirm `process_knowledge` exists in Qdrant. |
| First request hangs for ~30s+ | Embedding model downloading on demand (local install) | Pre-warm with any `query` call, or use the Docker image (model pre-baked). |
| `configuration error: EMBEDDING_MODEL_DIR: ...` and exit 2 at start | Directory missing, not absolute, a symlink, or missing a model file | Run `python fetch_model.py --verify DIR`; refetch with `--dest` into a new directory. |
| `configuration error: QDRANT_API_KEY_FILE: ...` and exit 2 at start | Key file missing, reached through a symbolic link (any component; macOS `/tmp` is one), readable by other users, group-writable, empty, or both `QDRANT_API_KEY` and `QDRANT_API_KEY_FILE` set | The message says which; e.g. `chmod 0440` the file and set only one of the two variables. |
| `configuration error: the host of QDRANT_URL is not in QDRANT_API_KEY_ALLOWED_HOSTS ...` and exit 2 at start | A key is host-checked (it comes from `QDRANT_API_KEY_FILE`, or the setting is set) and `QDRANT_URL` names another host | Add the host: `QDRANT_API_KEY_ALLOWED_HOSTS=qdrant,<your host>`. See [Where the key may be sent](#where-the-key-may-be-sent). |
| `backend_unavailable`; the log shows `QdrantRedirectRefused: Qdrant answered HTTP 3xx` | `QDRANT_URL` points at something that redirects (a proxy, `http` to `https`, a moved path) | Set `QDRANT_URL` to the final address; a request carrying the key never follows a redirect. |
| `process_validate` reports `Unknown knowledge_type` | Schema not mounted / wrong `SCHEMA_PATH` | Mount `_schema.yaml` and point `SCHEMA_PATH` at it. |
| `process_validate` never flags duplicates | Backend down (the duplicate search is skipped; the log shows `duplicate check skipped: <exception class>`) or `DUPLICATE_THRESHOLD` too high | Confirm Qdrant reachable; lower the threshold if needed. |
| `MCP SDK not installed` on startup | `mcp` package missing | `pip install -r requirements.txt`. CLI test mode works without it. |
| Container runs as root | Old image | Rebuild; verify `docker run --rm --entrypoint sh <img> -c 'id -un'` → `appuser`. |

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
