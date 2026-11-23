#!/usr/bin/env python3
"""Process Knowledge MCP Server.

Exposes three MCP tools backed by the `process_knowledge` Qdrant collection:

    process_query    — semantic search over knowledge corpus
    process_lookup   — exact-id lookup
    process_validate — schema validation + duplicate detection (semantic similarity)

Transport: stdio (MCP standard).

Configuration via environment variables:
    QDRANT_URL          (default http://localhost:6333)
    QDRANT_API_KEY      (optional)
    QDRANT_API_KEY_FILE (optional — read the key from this file instead)
    QDRANT_API_KEY_ALLOWED_HOSTS (optional — the only hosts the key is sent
                         to; default for a key file: localhost, 127.0.0.1,
                         ::1, qdrant. See docs/ADMINISTRATOR.md)
    EMBEDDING_MODEL     (default sentence-transformers/all-MiniLM-L6-v2)
    EMBEDDING_MODEL_DIR (optional — load the model from this absolute path,
                         never download it; see docs/ADMINISTRATOR.md)
    SCHEMA_PATH         (default /knowledge/_schema.yaml)
    AUDIT_BUS_URL       (optional — POST tool invocations as audit events)
    DUPLICATE_THRESHOLD (default 0.85)

All tool inputs are validated via Pydantic. Errors are sanitized — internal
exceptions are converted to typed error responses, never raw stack traces.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import stat
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies

import requests
import yaml
from urllib3.util import parse_url
from pydantic import BaseModel, Field, ValidationError, field_validator

# MCP SDK — defer import error to runtime so module is loadable for tests
try:
    from mcp.server import Server  # type: ignore
    from mcp.server.stdio import stdio_server  # type: ignore
    from mcp.types import TextContent, Tool  # type: ignore
    HAVE_MCP = True
except Exception:
    HAVE_MCP = False
    Server = object  # type: ignore[assignment,misc]


# Single version source (semver); reported to MCP clients as serverInfo.version.
__version__ = "1.0.5"

COLLECTION = "process_knowledge"
NAMESPACE = uuid.UUID("c0c0c0c0-c0c0-c0c0-c0c0-c0c0c0c0c0c0")

# Upper bound on the JSON-serialized size of a process_validate candidate.
MAX_CANDIDATE_CHARS = 50_000
# Scroll pages q_lookup reads (64 points each) before giving up on a domain match.
_MAX_SCROLL_PAGES = 100
# Record fields whose text represents a record in vector space (plus `steps`).
# Must stay identical to ingest.embedding_text(); the offline tests assert it.
_EMBED_FIELDS = ("name", "condition", "action", "scenario", "standard_behavior")

logger = logging.getLogger("process-knowledge-mcp")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# ---------------------------------------------------------------------------
# Shared with ingest.py: configuration errors, the offline embedding model
# (EMBEDDING_MODEL_DIR), credentials from files (QDRANT_API_KEY_FILE) and
# where the key may be sent (QDRANT_API_KEY_ALLOWED_HOSTS).
#
# ingest.py carries an identical copy of everything from here to the end of
# qdrant_request() (the Docker image ships server.py alone); the offline
# tests assert the two copies have the same source.
# ---------------------------------------------------------------------------
class ConfigError(RuntimeError):
    """Configuration that cannot work. The message names the setting at fault
    and never contains a secret value."""


# Files fastembed reads besides the model's own (model_file, additional_files).
# It treats config.json (pad token id) and special_tokens_map.json (special
# tokens) as optional, but a missing one can silently change how text is
# tokenized and padded, so offline loading requires both.
OFFLINE_MODEL_FILES = (
    "config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)
# huggingface_hub switches set when EMBEDDING_MODEL_DIR is in use, as defence
# in depth: fastembed is never asked to download, and these make the hub
# library refuse to even if something asked it to.
HF_OFFLINE_SWITCHES = {"HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}


def check_model_dir(model_dir: str) -> Path:
    """The directory EMBEDDING_MODEL_DIR names, checked before fastembed loads."""
    path = Path(model_dir)
    if not path.is_absolute():
        raise ConfigError(f"EMBEDDING_MODEL_DIR must be an absolute path, got {model_dir!r}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise ConfigError(f"EMBEDDING_MODEL_DIR: {model_dir} does not exist") from None
    except OSError as exc:
        raise ConfigError(f"EMBEDDING_MODEL_DIR: cannot read {model_dir}: {exc.strerror}") from None
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"EMBEDDING_MODEL_DIR: {model_dir} is a symbolic link; name the directory itself")
    if not stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"EMBEDDING_MODEL_DIR: {model_dir} is not a directory")
    return path


def force_hf_offline() -> None:
    """Switch huggingface_hub to offline mode, whether or not it is imported yet."""
    os.environ.update(HF_OFFLINE_SWITCHES)
    # huggingface_hub reads these once, when it is first imported.
    constants = sys.modules.get("huggingface_hub.constants")
    if constants is not None:
        constants.HF_HUB_OFFLINE = True
        constants.HF_HUB_DISABLE_TELEMETRY = True


def load_offline_embedder(model_name: str, model_dir: str):
    """A fastembed TextEmbedding loaded from model_dir; it never downloads.

    Raises ConfigError, before any network library is asked for anything, if
    the directory is missing or lacks a file the model needs, and if fastembed
    cannot load what is there.
    """
    path = check_model_dir(model_dir)
    force_hf_offline()
    from fastembed import TextEmbedding

    description = next(
        (
            m
            for m in TextEmbedding.list_supported_models()
            if m["model"].lower() == model_name.lower()
        ),
        None,
    )
    if description is None:
        raise ConfigError(f"EMBEDDING_MODEL: {model_name!r} is not a model fastembed supports")
    needed = [description["model_file"], *description.get("additional_files", []), *OFFLINE_MODEL_FILES]
    unusable = []
    for name in needed:
        try:
            st = os.lstat(path / name)
        except OSError:
            unusable.append(f"{name} (missing)")
            continue
        if not stat.S_ISREG(st.st_mode):
            unusable.append(f"{name} (not a regular file)")
        elif st.st_size == 0:
            unusable.append(f"{name} (empty)")
    if unusable:
        raise ConfigError(
            f"EMBEDDING_MODEL_DIR: {model_dir} is incomplete for {model_name}: "
            + ", ".join(unusable)
        )
    try:
        # specific_model_path makes fastembed load from the directory without
        # consulting the hub; cache_dir is the same directory so fastembed
        # creates no cache of its own (it mkdirs cache_dir, a no-op when it
        # exists); local_files_only is fastembed's own no-download switch.
        return TextEmbedding(
            model_name=model_name,
            specific_model_path=str(path),
            cache_dir=str(path),
            local_files_only=True,
        )
    except Exception as exc:
        raise ConfigError(
            f"EMBEDDING_MODEL_DIR: loading {model_name} from {model_dir} failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


# Upper bound on a credential file's size; an API key is far smaller.
MAX_SECRET_FILE_BYTES = 4096


def _secret_path_components(file_var: str, path: str) -> list[str]:
    """The components of `path`, made absolute against the working directory
    (os.getcwd() is already physical) but NOT resolved: "" and "." dropped,
    ".." refused, since its meaning depends on the links before it."""
    if not path.startswith("/"):
        path = os.getcwd() + "/" + path
    parts = [c for c in path.split("/") if c not in ("", ".")]
    if ".." in parts:
        raise ConfigError(f"{file_var}: the path has a '..' component; give it without one")
    return parts


def _is_symlink_at(name: str, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _open_secret_no_follow(file_var: str, path: str) -> int:
    """Open `path` read-only with no symbolic link in any component.

    Walks one descriptor at a time from "/": each directory is opened relative
    to the previous one with O_RDONLY | O_DIRECTORY | O_NOFOLLOW (openat(2)),
    the file with O_NOFOLLOW | O_NONBLOCK, so nothing is resolved twice and no
    component can be swapped for a link between a check and the open. The
    refusal of a link names that component's path, never the content. Same
    rules, and the same case table (tests/fixtures/secret-file-paths.json), as
    bulletproof-memory's reader.
    """
    parts = _secret_path_components(file_var, path)
    if not parts:
        raise ConfigError(f"{file_var}: {path} is not a regular file")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    leaf_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | cloexec)
    try:
        for i, name in enumerate(parts):
            last = i == len(parts) - 1
            try:
                nfd = os.open(name, leaf_flags if last else dir_flags, dir_fd=fd)
            except OSError as exc:
                code = errno.errorcode.get(exc.errno or 0, "error")
                # ELOOP (Linux, macOS), EMLINK (FreeBSD), ENOTDIR (O_DIRECTORY
                # is checked first on some systems).
                if (last and exc.errno in (errno.ELOOP, errno.EMLINK)) or (
                    exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR) and _is_symlink_at(name, fd)
                ):
                    component = "/" + "/".join(parts[: i + 1])
                    raise ConfigError(
                        f"{file_var}: {component} is a symbolic link; no part of a secret "
                        "file's path may be one (give the real path)"
                    ) from None
                raise ConfigError(f"{file_var}: {path} cannot be opened ({code})") from None
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_secret(name: str) -> str | None:
    """Credential `name` from the environment, or from the file `name`_FILE names.

    An empty variable counts as unset; setting both is an error. No component
    of the path may be a symbolic link and none may be '..': the path is walked
    one directory at a time (_open_secret_no_follow), and the file is opened
    once, relative to its verified directory, with O_NOFOLLOW and O_NONBLOCK (a
    FIFO cannot stall start-up). It is checked on that descriptor: a regular file of
    at most MAX_SECRET_FILE_BYTES, no permission bit for other users and no
    group write; group read is allowed, for a secret shared through a group.
    One trailing newline (LF or CRLF) is stripped, and what remains must be a
    single line of printable ASCII with no surrounding spaces. Raises ConfigError, which
    names the variable; no message contains the value.
    """
    file_var = f"{name}_FILE"
    direct = os.environ.get(name) or None
    path = os.environ.get(file_var) or None
    if path is None:
        return direct
    if direct is not None:
        raise ConfigError(f"{name} and {file_var} are both set; set only one of them")
    # Fail closed where the platform lacks what the walk needs: without
    # O_NOFOLLOW a link would be followed, without O_NONBLOCK a FIFO could hang
    # start-up, without O_DIRECTORY or openat(2) the directories of the path
    # cannot be walked without following links.
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY"):
        if not isinstance(getattr(os, flag, None), int):
            raise ConfigError(
                f"{file_var}: this platform has no {flag}, so the file cannot be opened "
                "safely; refusing to read it"
            )
    if os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd:
        raise ConfigError(
            f"{file_var}: this platform cannot open a file relative to a directory, so the "
            "file cannot be opened safely; refusing to read it"
        )
    fd = _open_secret_no_follow(file_var, path)
    try:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{file_var}: {path} is not a regular file")
        if mode & 0o007:
            raise ConfigError(
                f"{file_var}: {path} has mode {mode:04o}; other users must have no "
                "access (e.g. chmod 0400, or 0440 to share it through a group)"
            )
        if mode & 0o022:
            raise ConfigError(f"{file_var}: {path} has mode {mode:04o}; it must not be group-writable")
        if st.st_size > MAX_SECRET_FILE_BYTES:
            raise ConfigError(
                f"{file_var}: {path} is {st.st_size} bytes; the limit is {MAX_SECRET_FILE_BYTES} bytes"
            )
        chunks: list[bytes] = []
        remaining = MAX_SECRET_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > MAX_SECRET_FILE_BYTES:
        raise ConfigError(f"{file_var}: {path} grew past the limit of {MAX_SECRET_FILE_BYTES} bytes")
    try:
        value = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{file_var}: {path} is not UTF-8 text") from None
    if value.endswith("\n"):
        value = value[:-1]
        if value.endswith("\r"):
            value = value[:-1]
    if not value:
        raise ConfigError(f"{file_var}: {path} is empty")
    # Checked here, at start: requests rejects a control character with an
    # error that quotes the value, and a byte order mark or other non-ASCII
    # character would fail, or be sent mangled, later inside the HTTP client.
    if any(not 0x20 <= ord(c) <= 0x7E for c in value):
        raise ConfigError(
            f"{file_var}: {path} must hold the key alone on one line, as printable "
            "ASCII (no control characters, byte order mark or other non-ASCII characters)"
        )
    if value != value.strip(" "):
        raise ConfigError(f"{file_var}: {path} has spaces around the key")
    return value


def secret_setting(name: str) -> tuple[str | None, ConfigError | None]:
    """read_secret() for a setting read at import: the error is returned, not
    raised, so a bad file fails the start-up check instead of the import."""
    try:
        return read_secret(name), None
    except ConfigError as exc:
        return None, exc


# Where the Qdrant key may be sent. QDRANT_API_KEY_ALLOWED_HOSTS (comma- or
# whitespace-separated host names or IP literals, compared case-insensitively
# and exactly; "[::1]" equals "::1") lists the only hosts a request carrying
# the key may go to, whatever the scheme. Unset or blank, a key from
# QDRANT_API_KEY_FILE may go to DEFAULT_QDRANT_ALLOWED_HOSTS (loopback, and
# the stack's service name, which is also the Docker image's QDRANT_URL host),
# and a key from QDRANT_API_KEY itself is not host-checked, as before: whoever
# sets the environment holds that key already. Bound or not, a request
# carrying the key never follows a redirect, and a host-checked one over plain
# http never goes through a proxy (a proxy is not a listed host).
QDRANT_ALLOWED_HOSTS_SETTING = "QDRANT_API_KEY_ALLOWED_HOSTS"
DEFAULT_QDRANT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1", "qdrant")


def _normalise_host(host: str) -> str:
    """How allowed hosts and URL hosts compare: lower case, no IPv6 brackets."""
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.lower()


def qdrant_key_hosts(name: str) -> tuple[str, ...] | None:
    """The hosts the key `name` may be sent to; None when it is not host-checked.

    QDRANT_API_KEY_ALLOWED_HOSTS, set to anything but blanks, binds a key from
    either source to the hosts it lists (separators alone list none, so every
    request carrying the key is refused). Unset or blank: a key from `name`_FILE
    is bound to DEFAULT_QDRANT_ALLOWED_HOSTS, one from `name` is not checked.
    """
    raw = os.environ.get(QDRANT_ALLOWED_HOSTS_SETTING, "")
    if raw.strip():
        return tuple(_normalise_host(h) for h in re.split(r"[\s,]+", raw) if h)
    if os.environ.get(f"{name}_FILE"):
        return DEFAULT_QDRANT_ALLOWED_HOSTS
    return None


def check_qdrant_url(url: str, allowed: tuple[str, ...]) -> None:
    """Raise ConfigError unless a request carrying the Qdrant key may go to url.

    url must be http:// or https://, printable ASCII with no space or
    backslash, with no user name, password or fragment, and its host must be in
    `allowed`. The host is read by urllib.parse and by urllib3 (the parser
    requests sends with), and the two must agree. No message contains the URL.
    """
    if not url or "\\" in url or any(not 0x21 <= ord(c) <= 0x7E for c in url):
        raise ConfigError(
            "QDRANT_URL must be printable ASCII with no spaces or backslashes; nothing was sent"
        )
    try:
        split = urlsplit(url)
        split_port = split.port
        parsed = parse_url(url)
    except ValueError:
        raise ConfigError("QDRANT_URL is not a valid URL; nothing was sent") from None
    if split.scheme not in ("http", "https") or (parsed.scheme or "").lower() != split.scheme:
        raise ConfigError("QDRANT_URL must be http:// or https://; nothing was sent")
    if "@" in split.netloc or parsed.auth is not None:
        raise ConfigError(
            "QDRANT_URL must not carry a user name or password (use QDRANT_API_KEY_FILE); "
            "nothing was sent"
        )
    if "#" in url:
        raise ConfigError("QDRANT_URL must not carry a fragment (#); nothing was sent")
    host = _normalise_host(split.hostname or "")
    if not host or host != _normalise_host(parsed.host or "") or split_port != parsed.port:
        raise ConfigError("the host of QDRANT_URL cannot be read unambiguously; nothing was sent")
    if host not in allowed:
        raise ConfigError(
            f"the host of QDRANT_URL is not in {QDRANT_ALLOWED_HOSTS_SETTING} (default for "
            f"QDRANT_API_KEY_FILE: {', '.join(DEFAULT_QDRANT_ALLOWED_HOSTS)}); nothing was sent"
        )


class QdrantRedirectRefused(RuntimeError):
    """Qdrant answered a request carrying the API key with a redirect (3xx).
    It is not followed; the message names the status, never the target."""


def qdrant_request(method: str, url: str, headers: dict, allowed: tuple[str, ...] | None, **kwargs):
    """Send one Qdrant request: requests.<method>(url, headers=headers, **kwargs).

    With an api-key header the request is never redirected: it is sent with
    allow_redirects=False and a 3xx answer raises QdrantRedirectRefused. When
    `allowed` is not None (the key is host-checked) check_qdrant_url must pass
    first, or ConfigError is raised and nothing is sent; over plain http it then
    goes direct, ignoring every proxy from the environment or system settings.
    Without the header the request is sent exactly as before.
    """
    keyed = "api-key" in headers
    if keyed:
        if allowed is not None:
            check_qdrant_url(url, allowed)
            if urlsplit(url).scheme == "http":
                # A None per key requests could take a proxy from, host-specific
                # "<scheme>://<host>" keys included, removes each one.
                kwargs["proxies"] = {k: None for k in (*getproxies(), "http", "https", "all")}
        kwargs["allow_redirects"] = False
    response = getattr(requests, method)(url, headers=headers, **kwargs)
    if keyed and 300 <= response.status_code < 400:
        raise QdrantRedirectRefused(
            f"Qdrant answered HTTP {response.status_code} (a redirect) to a request carrying "
            "the API key; it is not followed and nothing more was sent. Set QDRANT_URL to "
            "the address Qdrant itself answers on"
        )
    return response


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
class Config:
    # Trailing slash stripped, as ingest.py does, so a URL ending in "/" does
    # not produce "//collections/..." request paths.
    QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    # From QDRANT_API_KEY, or the file QDRANT_API_KEY_FILE names. A bad file is
    # held as QDRANT_API_KEY_ERROR: startup_check() exits on it and
    # _q_headers() refuses to build a request without the key.
    QDRANT_API_KEY, QDRANT_API_KEY_ERROR = secret_setting("QDRANT_API_KEY")
    # The hosts the key may go to, or None when it is not host-checked (a key
    # from QDRANT_API_KEY with QDRANT_API_KEY_ALLOWED_HOSTS unset).
    QDRANT_API_KEY_HOSTS = qdrant_key_hosts("QDRANT_API_KEY")
    EMBEDDING_MODEL = os.environ.get(
        "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"
    )
    # Opt-in: load the model from this directory and never download it.
    EMBEDDING_MODEL_DIR = os.environ.get("EMBEDDING_MODEL_DIR") or None
    SCHEMA_PATH = Path(os.environ.get("SCHEMA_PATH", "/knowledge/_schema.yaml"))
    AUDIT_BUS_URL = os.environ.get("AUDIT_BUS_URL") or None
    DUPLICATE_THRESHOLD = float(os.environ.get("DUPLICATE_THRESHOLD", "0.85"))


# ---------------------------------------------------------------------------
# Embedding model (lazy)
# ---------------------------------------------------------------------------
_embedder = None


def get_embedder():
    global _embedder
    if _embedder is None:
        if Config.EMBEDDING_MODEL_DIR:
            _embedder = load_offline_embedder(Config.EMBEDDING_MODEL, Config.EMBEDDING_MODEL_DIR)
            logger.info("Loaded embedder: %s from %s", Config.EMBEDDING_MODEL, Config.EMBEDDING_MODEL_DIR)
        else:
            from fastembed import TextEmbedding
            _embedder = TextEmbedding(model_name=Config.EMBEDDING_MODEL)
            logger.info("Loaded embedder: %s", Config.EMBEDDING_MODEL)
    return _embedder


def embed(text: str) -> list[float]:
    # fastembed applies mean pooling + L2 normalization internally, matching
    # SentenceTransformer(..., normalize_embeddings=True). Verified identical:
    # cosine 1.00000000, max|delta| 1.3e-07 (float32 rounding) on the same model.
    return next(iter(get_embedder().embed([text]))).tolist()


# ---------------------------------------------------------------------------
# Qdrant helpers
# ---------------------------------------------------------------------------
def _q_headers() -> dict:
    if Config.QDRANT_API_KEY_ERROR is not None:
        # Never send a Qdrant request without the key the operator configured.
        raise ConfigError(str(Config.QDRANT_API_KEY_ERROR))
    h = {"Content-Type": "application/json"}
    if Config.QDRANT_API_KEY:
        h["api-key"] = Config.QDRANT_API_KEY
    return h


def q_search(
    query_text: str,
    domain: str | None = None,
    limit: int = 5,
) -> list[dict]:
    vec = embed(query_text)
    body: dict[str, Any] = {"vector": vec, "limit": limit, "with_payload": True}
    if domain:
        body["filter"] = {
            "must": [{"key": "domain", "match": {"value": domain}}]
        }
    r = qdrant_request(
        "post", f"{Config.QDRANT_URL}/collections/{COLLECTION}/points/search",
        _q_headers(), Config.QDRANT_API_KEY_HOSTS, json=body, timeout=30,
    )
    r.raise_for_status()
    return r.json().get("result", [])


def q_lookup(record_id: str, domain: str | None = None) -> dict | None:
    """Lookup by record id. Domain is optional — when provided and exact (dotted),
    we attempt the deterministic UUID5 first; otherwise fall back to scroll filter
    on the `id` payload field which is authoritative.
    """
    # Fast path: exact dotted domain lets us compute the deterministic point id
    if domain and "." in domain:
        point_id = str(uuid.uuid5(NAMESPACE, f"process_knowledge://{domain}/{record_id}"))
        r = qdrant_request(
            "get", f"{Config.QDRANT_URL}/collections/{COLLECTION}/points/{point_id}?with_payload=true",
            _q_headers(), Config.QDRANT_API_KEY_HOSTS, timeout=30,
        )
        if r.status_code == 200:
            return r.json().get("result")
        # fall through to scroll on miss

    # Authoritative path: scroll by payload `id` field
    body: dict[str, Any] = {
        "filter": {"must": [{"key": "id", "match": {"value": record_id}}]},
        "limit": 64 if domain else 5, "with_payload": True,
    }
    # With a domain, page through every point carrying this id (following
    # next_page_offset) before concluding there is no match: a single short
    # page missed a record in the requested domain whenever more than one
    # page of same-id records from other domains came back first.
    for _ in range(_MAX_SCROLL_PAGES):
        r = qdrant_request(
            "post", f"{Config.QDRANT_URL}/collections/{COLLECTION}/points/scroll",
            _q_headers(), Config.QDRANT_API_KEY_HOSTS, json=body, timeout=30,
        )
        r.raise_for_status()
        result = r.json().get("result", {})
        pts = result.get("points", [])
        if not domain:
            return pts[0] if pts else None
        # Post-filter rather than filter server-side, to avoid a keyword-equality
        # miss on sub-domains. A caller-supplied domain is a constraint, not a
        # preference: if nothing under it matches, the answer is None. Falling
        # through to pts[0] handed back a record from an unrelated domain — the
        # requested scope silently ignored.
        for p in pts:
            d = p.get("payload", {}).get("domain", "")
            if d == domain or d.startswith(domain + "."):
                return p
        offset = result.get("next_page_offset")
        if offset is None:
            return None
        body["offset"] = offset
    logger.warning("q_lookup: gave up after %d scroll pages for id %r",
                   _MAX_SCROLL_PAGES, record_id)
    return None


# ---------------------------------------------------------------------------
# Schema loader
# ---------------------------------------------------------------------------
def load_schema() -> dict:
    if not Config.SCHEMA_PATH.exists():
        return {}
    try:
        return yaml.safe_load(Config.SCHEMA_PATH.read_text()) or {}
    except Exception as exc:
        logger.warning("Failed to load schema: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# Audit emitter (optional)
# ---------------------------------------------------------------------------
def audit(tool: str, args: dict, outcome: str, detail: dict | None = None) -> None:
    if not Config.AUDIT_BUS_URL:
        return
    try:
        requests.post(
            Config.AUDIT_BUS_URL,
            json={
                "tool": tool, "arguments": args,
                "outcome": outcome, "detail": detail or {},
                "service": "process-knowledge-mcp",
            },
            timeout=2,
        )
    except Exception as exc:
        # Never let audit failure block the tool response, but say so: a lost audit event
        # must not be silent. The class only: the message could name the bus URL.
        logger.warning("audit event for %s not sent: %s", tool, type(exc).__name__)


# ---------------------------------------------------------------------------
# Tool input models
# ---------------------------------------------------------------------------
class ProcessQueryArgs(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    domain: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=5, ge=1, le=50)


class ProcessLookupArgs(BaseModel):
    id: str = Field(..., min_length=1, max_length=200)
    domain: str | None = Field(default=None, max_length=200)


class ProcessValidateArgs(BaseModel):
    candidate: dict
    target_domain: str = Field(..., min_length=1, max_length=200)

    @field_validator("candidate")
    @classmethod
    def _bound_candidate(cls, v: dict) -> dict:
        # Every other tool input has a length bound; without one, an arbitrarily
        # large candidate went straight to the embedder.
        size = len(json.dumps(v, default=str))
        if size > MAX_CANDIDATE_CHARS:
            raise ValueError(
                f"candidate is {size} chars as JSON; the limit is {MAX_CANDIDATE_CHARS}"
            )
        return v


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
def tool_process_query(raw: dict) -> dict:
    try:
        args = ProcessQueryArgs(**raw)
    except ValidationError as e:
        audit("process_query", raw, "validation_error")
        return {"error": "invalid_arguments", "detail": e.errors()}
    try:
        hits = q_search(args.query, args.domain, args.limit)
    except Exception:
        audit("process_query", raw, "backend_error")
        logger.exception("q_search failed")
        return {"error": "backend_unavailable"}

    results = []
    for h in hits:
        p = h.get("payload", {})
        results.append({
            "score": h.get("score"),
            "id": p.get("id"),
            "knowledge_type": p.get("knowledge_type"),
            "domain": p.get("domain"),
            "name": p.get("name"),
            "status": p.get("status"),
            "tags": p.get("tags", []),
            "source_file": p.get("source_file"),
            "record": p.get("record"),
        })
    audit("process_query", raw, "ok", {"hits": len(results)})
    return {"results": results, "query": args.query, "domain_filter": args.domain}


def tool_process_lookup(raw: dict) -> dict:
    try:
        args = ProcessLookupArgs(**raw)
    except ValidationError as e:
        audit("process_lookup", raw, "validation_error")
        return {"error": "invalid_arguments", "detail": e.errors()}
    try:
        rec = q_lookup(args.id, args.domain)
    except Exception:
        audit("process_lookup", raw, "backend_error")
        logger.exception("q_lookup failed")
        return {"error": "backend_unavailable"}

    if rec is None:
        audit("process_lookup", raw, "not_found")
        return {"found": False, "id": args.id}
    audit("process_lookup", raw, "ok")
    return {"found": True, "id": args.id, "record": rec.get("payload"), "point_id": rec.get("id")}


def tool_process_validate(raw: dict) -> dict:
    try:
        args = ProcessValidateArgs(**raw)
    except ValidationError as e:
        audit("process_validate", raw, "validation_error")
        return {"error": "invalid_arguments", "detail": e.errors()}

    schema = load_schema()
    errors: list[str] = []
    suggestions: list[dict] = []

    cand = args.candidate
    # The type comes from `knowledge_type`, else its `type` alias, else the
    # record's shape. A key that is present with a non-string value is an
    # error, falsy ones (0, False, [], {}, None) included: they used to fall
    # through the `or` chain to _infer_type and validate silently.
    supplied = [cand[k] for k in ("knowledge_type", "type") if k in cand and cand[k] != ""]
    ktype = supplied[0] if supplied else _infer_type(cand)
    if supplied and not isinstance(ktype, str):
        # A list or dict passes Pydantic (candidate is any mapping) and then
        # raised TypeError as a dict key below.
        errors.append("knowledge_type must be a string")
    elif not ktype:
        errors.append("Cannot determine knowledge_type (must be one of: rule|decision_tree|sop|edge_case)")
    else:
        type_def = schema.get("knowledge_types", {}).get(ktype)
        if not type_def:
            errors.append(f"Unknown knowledge_type: {ktype}")
        else:
            for req in type_def.get("required_fields", []):
                if req not in cand:
                    errors.append(f"Missing required field: {req}")

    # Duplicate detection via semantic similarity
    # Use root-domain prefix matching: if target is "security", we want to find
    # candidates in "security.cis_controls", "security.network", etc.
    # The candidate is embedded exactly as ingest.py embeds stored records,
    # so it scores against them like for like.
    text = embedding_text(cand)
    if text:
        try:
            # Search WITHOUT domain filter — duplicates can hide in any sub-domain
            hits = q_search(text, domain=None, limit=5)
            for h in hits:
                if h.get("score", 0) >= Config.DUPLICATE_THRESHOLD:
                    p = h.get("payload", {})
                    p_domain = p.get("domain", "")
                    target_root = args.target_domain.split(".")[0]
                    in_scope = (p_domain == args.target_domain
                                or p_domain.startswith(target_root + ".")
                                or p_domain == target_root)
                    suggestions.append({
                        "type": "potential_duplicate",
                        "score": round(h.get("score", 0), 3),
                        "existing_id": p.get("id"),
                        "existing_name": p.get("name"),
                        "existing_domain": p_domain,
                        "in_target_scope": in_scope,
                        "advice": "Consider whether this candidate is a true duplicate or a refinement",
                    })
        except Exception as exc:
            # The check could not run, so "no duplicate found" would be untrue: log it and
            # tell the caller. The class only: the message could name the Qdrant URL.
            logger.warning("duplicate check skipped: %s", type(exc).__name__)
            suggestions.append({
                "type": "duplicate_check_unavailable",
                "advice": "Duplicates were not checked (the vector store did not answer); validate again later",
            })

    # Domain consistency
    # Present-but-not-a-string is an error whatever its truthiness: the old
    # `if cand_domain and ...` let 0, False, [], {} and None through as "no domain".
    cand_domain = cand.get("domain", "")
    if "domain" in cand and not isinstance(cand_domain, str):
        errors.append("domain must be a string")
    elif cand_domain and not cand_domain.startswith(args.target_domain.split(".")[0]):
        suggestions.append({
            "type": "domain_mismatch",
            "candidate_domain": cand_domain,
            "target_domain": args.target_domain,
            "advice": f"Candidate domain {cand_domain!r} doesn't match target_domain root {args.target_domain.split('.')[0]!r}",
        })

    valid = len(errors) == 0
    audit("process_validate", raw, "ok",
          {"valid": valid, "errors": len(errors), "suggestions": len(suggestions)})
    return {
        "valid": valid,
        "errors": errors,
        "suggestions": suggestions,
        "knowledge_type": ktype,
    }


def embedding_text(record: dict) -> str:
    """Text that represents a record in vector space.

    Identical to ingest.embedding_text() (the Docker image ships server.py
    alone, so the function is duplicated rather than imported; the offline
    tests assert the two agree). Values are str()-coerced and empty or null
    fields are skipped.
    """
    parts: list[Any] = [record.get(field) for field in _EMBED_FIELDS]
    if isinstance(record.get("steps"), list):
        parts.extend(str(s) for s in record["steps"])
    return " ".join(str(p) for p in parts if p).strip()


def _infer_type(cand: dict) -> str | None:
    if "condition" in cand and "action" in cand:
        return "rule"
    if "root" in cand and isinstance(cand["root"], dict):
        return "decision_tree"
    if "steps" in cand and isinstance(cand["steps"], list):
        return "sop"
    if "scenario" in cand and "standard_behavior" in cand and "exception" in cand:
        return "edge_case"
    return None


# ---------------------------------------------------------------------------
# MCP server wiring
# ---------------------------------------------------------------------------
TOOL_DEFS = [
    {
        "name": "process_query",
        "description": "Semantic search over the process knowledge base. Returns top-K matches ranked by relevance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural-language search query"},
                "domain": {"type": "string", "description": "Optional domain filter (e.g. 'security.cis_controls')"},
                "limit": {"type": "integer", "description": "Max results (1-50, default 5)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "process_lookup",
        "description": "Exact-id lookup of a process knowledge record. Returns the full record or null.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Knowledge record ID (e.g. 'SEC-CIS-001')"},
                "domain": {"type": "string", "description": "Optional domain hint"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "process_validate",
        "description": "Validate a candidate process knowledge record against the schema and flag potential duplicates (semantic similarity).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate": {"type": "object", "description": "The candidate record to validate"},
                "target_domain": {"type": "string", "description": "Domain for context (e.g. 'security')"},
            },
            "required": ["candidate", "target_domain"],
        },
    },
]


def _dispatch_tool(name: str, args: dict) -> dict:
    tools = {
        "process_query": tool_process_query,
        "process_lookup": tool_process_lookup,
        "process_validate": tool_process_validate,
    }
    if name not in tools:
        return {"error": "unknown_tool", "name": name}
    try:
        return tools[name](args)
    except Exception:
        # Last line of the error-sanitization contract: an unexpected
        # exception is logged server-side and never returned as raw text.
        logger.exception("%s failed unexpectedly", name)
        return {"error": "internal_error"}


async def run_stdio() -> None:
    if not HAVE_MCP:
        logger.error("MCP SDK not installed. Install: pip install mcp")
        sys.exit(1)
    server = Server("process-knowledge-mcp", version=__version__)

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [Tool(**t) for t in TOOL_DEFS]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        result = _dispatch_tool(name, arguments or {})
        return [TextContent(type="text", text=json.dumps(result, indent=2, default=str))]

    async with stdio_server() as (read, write):
        await server.run(
            read, write,
            server.create_initialization_options(),
        )


def startup_check() -> None:
    """Fail at start on configuration that cannot work. Raises ConfigError.

    With EMBEDDING_MODEL_DIR set the model is loaded here, so a missing,
    incomplete or unloadable directory stops the process before it serves. A
    host-checked key with a QDRANT_URL it may not go to stops it too.
    """
    if Config.QDRANT_API_KEY_ERROR is not None:
        raise ConfigError(str(Config.QDRANT_API_KEY_ERROR))
    if Config.QDRANT_API_KEY and Config.QDRANT_API_KEY_HOSTS is not None:
        check_qdrant_url(Config.QDRANT_URL, Config.QDRANT_API_KEY_HOSTS)
    if Config.EMBEDDING_MODEL_DIR:
        get_embedder()


def main() -> None:
    """Entry point. Runs MCP stdio loop or one-shot CLI."""
    try:
        startup_check()
    except ConfigError as exc:
        # The log goes to stderr; stdout is the MCP channel.
        logger.error("configuration error: %s", exc)
        sys.exit(2)

    if len(sys.argv) > 1 and sys.argv[1] in ("query", "lookup", "validate"):
        # CLI mode for testing
        cmd = sys.argv[1]
        try:
            args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        except json.JSONDecodeError as e:
            print(f"Invalid JSON args: {e}", file=sys.stderr)
            sys.exit(2)
        result = _dispatch_tool(f"process_{cmd}", args)
        print(json.dumps(result, indent=2, default=str))
        return

    # Default: MCP stdio loop
    import asyncio
    asyncio.run(run_stdio())


if __name__ == "__main__":
    main()
