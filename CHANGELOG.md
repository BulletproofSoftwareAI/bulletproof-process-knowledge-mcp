# Changelog

All notable changes to this project are documented here. The project follows
[Semantic Versioning](https://semver.org/). The version lives in one place,
`__version__` in `server.py`, and is reported to MCP clients as
`serverInfo.version` in the `initialize` response.

## 1.0.10 — 2027-01-01

No tool behaviour and no dependency changed.

### Changed

- **New briefing and slide deck.** They describe 1.0.9 (before: 1.0.6). The video is still the one for 1.0.6.
- `compose.yaml` starts the 1.0.9 image; in the 1.0.9 tag it still starts 1.0.8. It names the image once, for `server` and `ingest`. An
  existing Compose install can stay as it is. To move to 1.0.9, take the new file; the next `docker compose run` uses the new image.
- **From 1.0.10 on, each release attaches a compose file that starts exactly that release**,
  `bulletproof-process-knowledge-mcp-docker-compose.yml`, pinned by digest and listed in the checksum file. The `compose.yaml` inside
  a tag names the release before it. See docs/INSTALL.md. Nothing to do for an existing install.

## 1.0.9 — 2026-12-19

One runtime dependency changed; no tool behaviour changed.

### Changed
- `filelock` 4.2.1 → 4.3.0 in `requirements.lock.txt` (hash-locked; published on PyPI
  2026-11-22, past the 14-day cooldown). `docs/process-knowledge-mcp.cyclonedx.json` lists
  4.3.0 with its wheel's sha256.
- `compose.yaml` runs the 1.0.8 release image,
  `ghcr.io/bulletproofsoftwareai/bulletproof-process-knowledge-mcp:1.0.8`, pinned by
  digest. Releases are now published under the organisation's GHCR namespace
  (`bulletproofsoftwareai`) by the shared `tool-release` workflow; the 1.0.7 pin named
  `bulletproofsoftware-ai`.
- The README infographic is regenerated; CI skips builds and tests for pull requests that
  change only docs or media.

## 1.0.8 — 2026-12-11

No runtime dependency and no tool behaviour changed.

### Changed
- `compose.yaml` pulls the published release image, pinned by digest, for `ingest` and
  `server` instead of building it from the Dockerfile; the README's compose comment says
  so. The pin in this release is the 1.0.7 image (the 1.0.8 digest exists only once this
  release is published); a later change on `main` moves it to 1.0.8.
- Releases are scanned for secrets (gitleaks), built, scanned (trivy; a fixable HIGH or
  CRITICAL fails), signed with cosign (keyless), given an SPDX SBOM attestation and
  published to GHCR by `.github/workflows/release.yml`, which calls the organisation's
  shared `tool-release` workflow (pinned by commit). A pull request that changes the
  image's inputs runs it as a dry run.
- CI: the CodeQL Action moves from v3 to v4.39.3 (pinned by commit).
- The NotebookLM media set (`media/`, `docs/media/infographic.png`) is regenerated.

### Fixed
- `ingest.py` reads the Qdrant key with `read_secret()` and, when the key file is bad,
  prints only the `ConfigError` raised (which names the setting, never the value). The held
  error is renamed `QDRANT_CONFIG_ERROR` in `ingest.py` and `server.py`. (CodeQL
  clear-text-logging alert.)
- `fetch_model.py` names the modes it writes as stat-flag constants: 0444 for the model
  files and 0555 for the directory `--dest` publishes, 0644 for the manifest
  `--generate-manifest` writes. Tests pin them, including under umask 000 and 077.
  (CodeQL file-permission alert.)
- The docs match the 1.0.7 code.

## 1.0.7 — 2026-11-28

### Added
- `compose.yaml`: a standalone stack with its own Qdrant (`qdrant/qdrant:v1.20.0`, pinned
  by digest, published on `127.0.0.1:${PKM_QDRANT_PORT:-6333}`) and, in the `tools`
  profile, `ingest` and `server` built from the Dockerfile. `docker compose run --rm -T
  server` is the MCP server on stdio. The Quick Start starts Qdrant with it in place of
  the unpinned `docker run ... qdrant/qdrant`, and the README links the suite's shared
  port table.

## 1.0.6 — 2026-11-23

### Fixed
- `process_validate` logs `duplicate check skipped: <exception class>` when
  the vector-store search fails (it was `except Exception: pass`). The
  response is unchanged: still no duplicate suggestions, still not fatal.
- A failed audit-bus post is logged (`audit event for <tool> not sent`); it
  still never blocks the tool response. Both log only the exception class,
  never its message, which could name a URL. (Code Hardener scan of 46a08b8,
  ruff S110 / bandit B110 at server.py:631 and :780.)

## 1.0.5 — 2026-11-17

Everything here is opt-in: with none of the new settings, behaviour is
unchanged, except that a request carrying the Qdrant key no longer follows a
redirect (see *Security*). No dependency, pin or version changed.

### Security
- **The Qdrant key goes only to an allowed host, and never follows a
  redirect** (independent review, HIGH: the key read from
  `QDRANT_API_KEY_FILE` was sent to whatever `QDRANT_URL` named, and
  `requests` followed redirects with the `api-key` header kept). Every Qdrant
  request in `server.py` (search, point lookup, scroll) and `ingest.py`
  (collection read, delete, create, payload indexes, upsert) now goes through
  `qdrant_request()`:
  - **`QDRANT_API_KEY_ALLOWED_HOSTS`** (new; comma- or whitespace-separated,
    compared case-insensitively and exactly) lists the only hosts the key may
    go to. Unset, a key from `QDRANT_API_KEY_FILE` may go to `localhost`,
    `127.0.0.1`, `::1` and `qdrant` (the stack's service name and the Docker
    image's `QDRANT_URL` host); a key from `QDRANT_API_KEY` is not
    host-checked, as before. Set, it binds a key from either source.
  - A host-checked key also needs an `http(s)://` `QDRANT_URL` with no user
    name, password, fragment, space or backslash, read alike by `urllib.parse`
    and `urllib3`; over plain http it bypasses every environment and system
    proxy. Outside the list the server exits 2 at start and `ingest.py`
    returns 2 (`--dry-run` included); nothing is sent.
  - **Behaviour change:** a request carrying the key, from either source, is
    sent with `allow_redirects=False`; a `3xx` answer raises
    `QdrantRedirectRefused`, whose message names the status only. Requests
    with no key are unchanged.
  - `fetch_model.py` sends no credential (it already checks each redirect hop
    itself) and the audit POST to `AUDIT_BUS_URL` carries no key; neither
    changed.

- **No symbolic link anywhere in `QDRANT_API_KEY_FILE`'s path** (independent
  review, MEDIUM: `O_NOFOLLOW` guarded only the last component, so
  `/safe/link/key` through a directory link was followed). The path is made
  absolute against the working directory but not resolved; `..` is refused;
  each directory is opened with `O_DIRECTORY | O_NOFOLLOW` relative to the one
  before, and the file relative to its directory with `O_NOFOLLOW |
  O_NONBLOCK`. A refusal names the linked component's path, never the content.
  A platform without `O_DIRECTORY` or `openat` refuses the variable. The rules
  and case table (`tests/fixtures/secret-file-paths.json`, pinned copy) are
  bulletproof-memory's. Consequences: on macOS give `/private/tmp/...`, not
  `/tmp/...`; a Kubernetes Secret volume needs a `subPath` mount (or an
  init-container copy), as `..data` is a link.

- **`fetch_model.py --dest` is safely repeatable** (independent review,
  MEDIUM: a rerun after a completed run, or after a kill right after the
  rename, exited 1 because `DIR` existed, and a kill earlier left
  `.partial-*` staging forever). An existing `DIR` is verified against the
  manifest instead: exit 0 with nothing fetched or written when it matches,
  exit 1 leaving it untouched when it does not (never overwritten or
  repaired). Stale staging this tool owns (exact name `.DIR.partial-` plus
  tempfile's 8 characters, a real directory, the current user's) is removed
  at start, under an exclusive `flock` on the parent that refuses a
  concurrent run. The publish is an atomic no-replace rename (`renameat2`
  `RENAME_NOREPLACE` / `renamex_np` `RENAME_EXCL`) followed by an fsync of the
  parent. `--generate-manifest` stages beside its output under the same
  rules instead of in the system temporary directory. `--verify` is
  unchanged and read-only.

### Added
- **`EMBEDDING_MODEL_DIR`: load the embedding model from a directory, with no
  network request.** For containers with no internet access. The server and
  `ingest.py` load `EMBEDDING_MODEL` with `fastembed`'s `specific_model_path`
  (which skips the download step), `local_files_only=True` and the directory
  as `cache_dir`, and set `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1`
  first. The path must be absolute and a real directory holding the model
  file, `config.json`, `special_tokens_map.json`, `tokenizer.json` and
  `tokenizer_config.json` as non-empty regular files; otherwise the server
  logs `configuration error: EMBEDDING_MODEL_DIR: ...` and exits 2 at start,
  and `ingest.py` returns 2 before its first Qdrant request.
- **`fetch_model.py` and `model-manifest.json`.** `--dest DIR` downloads the
  model at image build time and checks every file's size and SHA-256 against
  the committed manifest, which pins `sentence-transformers/all-MiniLM-L6-v2`
  to commit `d13954661f83248295ba75c1ed411eef3b7b936e` of
  `Qdrant/all-MiniLM-L6-v2-onnx`: five files, 91,102,036 bytes (86.9 MiB).
  `--verify DIR` exits 0 only when the directory holds exactly those files
  (an extra file fails) and neither they nor the directory are group- or
  other-writable. `--dest` follows redirects itself and refuses any hop that
  is not https. The `Dockerfile` copies `fetch_model.py` and
  `model-manifest.json` into `/app/` (root-owned), so
  `python -I /app/fetch_model.py --verify "$EMBEDDING_MODEL_DIR"` runs in the
  image; a deployment that sets `EMBEDDING_MODEL_DIR` must run it at start, and
  the directory must not be writable by the service user. `--generate-manifest FILE --revision COMMIT` is the
  maintainer step that writes a new manifest.
- **`QDRANT_API_KEY_FILE`: read the Qdrant key from a file.** Opened once with
  `O_NOFOLLOW` and `O_NONBLOCK`; refused unless it is a regular file of at
  most 4096 bytes with no permission bit for other users and no group write
  (group read is allowed). One trailing newline is stripped; the rest must be
  printable ASCII (a byte order mark is refused at start). Setting both
  `QDRANT_API_KEY` and `QDRANT_API_KEY_FILE` is an error. A bad file stops
  the server at start (exit 2) and `ingest.py` (return 2); errors name the
  variable, never the value.

### Documentation
- `docs/ADMINISTRATOR.md`: new sections *Running with no network* (fetching,
  verifying, read-only root filesystem, the cache variables to redirect when
  the setting is not used) and *Credentials from files*.

### Tests
- `tests/test_offline_model.py`, `tests/test_fetch_model.py`,
  `tests/test_secret_files.py`, `tests/test_secret_file_paths.py` (the shared
  case table), `tests/test_fetch_model_rerun.py` (a SIGKILL sweep across five
  kill points, each followed by a rerun) and `tests/test_qdrant_key_origin.py` (real
  HTTP listeners on 127.0.0.1 stand in for Qdrant and for the wrong host,
  redirect target and proxy the key must never reach). Model loading is tested with a tiny ONNX model
  the tests build, with socket connections blocked; one further test embeds
  with the real model when `PK_TEST_REAL_MODEL_DIR` names a fetched directory
  (skipped in CI).

## 1.0.4 — 2026-11-14

### Security
- **Triage row 12: `process_query` and `process_lookup` returned the first 200
  characters of the backend exception to the MCP caller** (#3). The response is
  now the constant `{"error": "backend_unavailable"}`; the exception and
  traceback still go to the server log (`q_search failed` / `q_lookup failed`).
- **Behaviour change:** the `message` field is gone from the
  `backend_unavailable` response. A client that showed it to diagnose a wrong
  `QDRANT_URL` now has to read the server log. `docs/HOW-TO-USE.md` and
  `SECURITY.md` are updated.
- **Triage row 14: the base image was not pinned by digest** (#3). The
  `Dockerfile` now names the `python:3.12-slim` build of 2026-10-28 (Python
  3.12.16, Debian 13) by digest.
- **Behaviour change:** rebuilding the image no longer picks up a newer Python
  build by itself; that now takes a digest change in the Dockerfile. Debian
  package fixes still arrive on every rebuild (`apt-get upgrade` in the
  Dockerfile). CI does not build the image; it was built on linux/arm64 only,
  the amd64 build was not run.
- Not changed: `process_validate` swallows a backend failure during duplicate
  detection without logging it. It returns nothing from the exception, so it
  is not part of row 12.
- New tests in `tests/test_offline.py`: `TestBackendErrorDetailStaysInTheLog`
  (2 cases) and `TestDockerfileBaseImagePinned` (1 case).

### CI
- **CodeQL is skipped, not failed, while code scanning is unavailable** (#1).
  Code scanning needs a public repository or Advanced Security. A gate job asks
  the API whether the repository is private and the analysis is skipped while
  it is; it starts by itself once the repository is public. The repository
  variable `CODEQL_ON_PRIVATE=true` forces it on.
- **The `ci` job and the CodeQL gate job run on the organization's self-hosted
  runner when the repository variable `BP_RUNNER_LINUX` is set**, and on
  `ubuntu-latest` when it is not (#2). Deleting the variable returns CI to
  GitHub-hosted runners. The CodeQL `analyze` job stays GitHub-hosted. The
  runner is aarch64: the hash-locked install of the unchanged
  `requirements.lock.txt` succeeds there with aarch64 wheels. The
  GitHub-hosted fallback was not exercised.

### Documentation
- **SBOM.** No dependency changed. The CycloneDX root component version is
  1.0.4; the component list is the 1.0.3 one.

## 1.0.3 — 2026-11-04

### Fixed
- **`process_validate` reports every non-string `domain` or `knowledge_type`,
  and a non-string `type` alias when the alias is used.** A falsy non-string
  (`0`, `false`, `null`, `[]`, `{}`) slipped past the truthiness checks: the
  domain was treated as absent and the type was inferred from the record's
  shape, so the candidate could validate with no error, contrary to
  HOW-TO-USE.md. A `domain` or `knowledge_type` key that is present with a
  non-string value now gives `domain must be a string` /
  `knowledge_type must be a string`; an empty string still counts as absent.
  The `type` alias is read only when `knowledge_type` is absent or `""` (a
  non-string `type` then gives `knowledge_type must be a string`); when
  `knowledge_type` holds any other value, `type` is ignored.
- **Behaviour change:** a candidate with `knowledge_type: null` and
  `type: "rule"` used to validate as a rule; it now reports
  `knowledge_type must be a string` (the present `null` is used and `type` is
  not consulted).
- **A test pins the candidate size cut-off exactly** (one character over the
  limit is rejected). The existing test overshot by about 40 characters, so
  moving the bound by one went unnoticed.

### Security
- Dependency bumps for the 7 MEDIUM advisories `trivy fs` reported against the
  1.0.2 lock, each fixed upstream: **mcp 1.28.1 → 1.30.0** (CVE-2026-59951,
  CVE-2026-116684, CVE-2026-116685, CVE-2026-116686), **h2 4.4.0 → 4.4.1**
  (CVE-2026-71554) and **PyJWT 2.14.0 → 2.15.1** (CVE-2026-101918,
  CVE-2026-102275). Every new version was published on PyPI more than 14 days
  before this release (h2 2026-08-03, mcp 2026-09-07, PyJWT 2026-09-28).
  `trivy fs` on the new lock: 0 findings at any severity. No other pin or hash
  changed; the lock still holds 55 packages, and the documented `uv pip compile`
  command reproduces it. CycloneDX and SBOM.md updated.

## 1.0.2 — 2026-11-04

### Fixed
- **`process_validate` embeds a candidate the way `ingest.py` embeds stored
  records.** It left out `steps` (an SOP candidate was embedded as its name
  alone) and kept empty fields as extra spaces, so real duplicates could score
  under `DUPLICATE_THRESHOLD` and go unflagged. Both files now build the text
  with the same function body, and a test asserts they agree.
- **`process_validate` no longer throws on a non-string `knowledge_type` or
  `domain`** (for example a list or a number). Both are reported in `errors`.
  Any other unexpected exception in a tool now returns
  `{"error": "internal_error"}` and is logged server-side, instead of reaching
  the caller as raw exception text.
- **`process_lookup` with a `domain` reads every scroll page.** It read one
  page of 5 same-id points and answered `found: false` when the record in the
  requested domain came later.
- **A `QDRANT_URL` ending in `/` works for the server**, as it already did for
  `ingest.py` (the server built `//collections/...` paths).
- **`ingest.py` sizes the collection from the embedding model** instead of a
  hard-coded 384, so a different `EMBEDDING_MODEL` no longer creates a
  collection that rejects every upsert.
- **`ingest.py` stops with an error when a payload index cannot be created**;
  the failure used to be ignored.

### Security
- `process_validate`'s `candidate` is bounded (50,000 characters as JSON). It
  was the one tool input with no size limit.

### Documentation
- Removed claims of contradiction detection: `process_validate` detects
  duplicates by semantic similarity only.
- `KNOWLEDGE_ROOT` was documented as a server setting with default
  `/knowledge`; the server never read it. It is now documented as `ingest.py`'s
  `--knowledge-root` default (`examples/knowledge`), and the unused server
  setting is removed.
- The audit POST is documented as best-effort and synchronous (each call waits
  up to the 2 s connect and 2 s read timeouts), not "fire-and-forget".
- MCP host registration through Docker now uses `docker run --rm -i`; the old
  `docker exec` example named a container no documented command starts.
- Corrected: supported versions (`1.0.x`), exact pins (not minimum versions),
  five direct dependencies (not six), CI triggers, Python 3.12 (3.11 untested),
  the `api-key` header, the Qdrant default port in `media/system-overview.md`
  (6333, not 6334), stale "external pipeline" wording, and the lock
  regeneration note (uv rewrites every comment). README notes that the media
  files describe 1.0.0.

## 1.0.1 — 2026-10-29

No functional change to the three tools (`process_query`, `process_lookup`,
`process_validate`).

### Fixed
- **Docker image builds again.** The Dockerfile still pre-downloaded the model
  with `sentence_transformers`, which the fastembed migration removed from the
  dependencies, so `docker build` failed. It now installs the hash-locked
  `requirements.lock.txt` on Python 3.12 (the version the lock was resolved
  for) and pre-downloads the same `all-MiniLM-L6-v2` model with fastembed into
  `FASTEMBED_CACHE_PATH`. The build toolchain (`build-essential`) is gone:
  every dependency ships a wheel.
- MCP `initialize` reported the MCP SDK version as the server version; it now
  reports this project's version.

### Security
- **Hash-locked dependencies.** `requirements.lock.txt` (55 exact
  pins) now carries sha256 hashes for every distribution, so
  `pip install -r requirements.lock.txt` verifies each download. CI and the
  Dockerfile install it with `--require-hashes`.
- **Dependency security bumps** clearing every fixable HIGH/CRITICAL that
  `trivy` reported against the 1.0.0 lock (40 findings): `qdrant-client[fastembed]`
  1.18.0 -> 1.20.0 (fastembed 0.8.0 -> 0.9.1, required for pillow 13),
  pillow 12.3.0 -> 13.0.0, PyJWT 2.13.0 -> 2.14.0, cryptography 49.0.0 -> 50.0.0,
  urllib3 2.7.0 -> 2.8.0, filelock 3.32.0 -> 4.2.1, certifi 2026.7.22 ->
  2026.10.18. `trivy fs` on the new lock: 0 HIGH/CRITICAL.
- The image upgrades OS packages and pip/setuptools/wheel at build time, then
  removes pip from the runtime image (its vendored urllib3/msgpack/setuptools
  pins were the only remaining fixable HIGH findings).
  Base-OS HIGH/CRITICAL findings with no upstream fix are listed in
  `docs/SECURITY-ACCEPTED-RISK.md`.

### Documentation
- `docs/process-knowledge-mcp.cyclonedx.json` regenerated for 1.0.1: root
  component `bulletproof-process-knowledge-mcp` 1.0.1 and the 55 packages of the
  new lock, each with a PyPI publisher SHA-256 that also appears in the lock.
- `requirements.txt` no longer says to regenerate the lock with `pip freeze`
  (that drops the hashes CI and the Dockerfile require); it gives the
  `uv pip compile ... --generate-hashes` command that reproduces the lock.
- The Docker examples in README and `docs/INSTALL.md` now reach Qdrant through
  `host.docker.internal` or a shared user-defined network. `localhost` inside
  the container pointed at the container itself.

### Upgrade notes
- None for stdio users beyond reinstalling from the lock. Docker users:
  rebuild the image. Existing Qdrant collections stay compatible: fastembed
  0.9.1 produces the same vectors as 0.8.0 for `all-MiniLM-L6-v2` (measured
  2026-10-29: cosine 1.00000000, max |delta| 7.3e-09).

## 1.0.0 — 2026-07-27

Initial open-source release: read-only MCP server over a `process_knowledge`
Qdrant collection with `ingest.py` and an example corpus.
