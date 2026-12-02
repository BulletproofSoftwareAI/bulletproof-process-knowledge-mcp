#!/usr/bin/env python3
"""Create and populate the `process_knowledge` Qdrant collection.

The MCP server in server.py is read-only — it never writes to Qdrant. This
script is the companion writer: it creates the collection with the vector
configuration the server expects and upserts knowledge records from YAML files.

It implements exactly the contract documented in docs/ADMINISTRATOR.md:

  * collection name  : process_knowledge
  * vector size      : the embedding model's output dimension, measured when
                       the collection is created (384 for the default
                       sentence-transformers/all-MiniLM-L6-v2)
  * distance         : Cosine (the server treats scores as cosine similarity)
  * point id         : UUID5(NAMESPACE, "process_knowledge://{domain}/{id}")
  * payload          : id, domain, knowledge_type, name, status, tags,
                       source_file, record

Input format — one or more YAML files, each holding a `records:` list. Files
beginning with an underscore (such as _schema.yaml) are skipped.

Usage:
    python ingest.py --knowledge-root examples/knowledge
    python ingest.py --knowledge-root examples/knowledge --dry-run
    python ingest.py --knowledge-root examples/knowledge --recreate

Environment:
    QDRANT_URL       default http://localhost:6333
    QDRANT_API_KEY   optional
    QDRANT_API_KEY_FILE  optional; read the key from this file instead
    QDRANT_API_KEY_ALLOWED_HOSTS  optional; the only hosts the key is sent to
                     (default for a key file: localhost, 127.0.0.1, ::1, qdrant)
    EMBEDDING_MODEL  default sentence-transformers/all-MiniLM-L6-v2
    EMBEDDING_MODEL_DIR  optional; load the model from this absolute path and
                     never download it (see docs/ADMINISTRATOR.md)
    KNOWLEDGE_ROOT   default for --knowledge-root (default examples/knowledge)
"""

from __future__ import annotations

import argparse
import errno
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

# Must match server.py exactly, or the server cannot resolve the points we
# write by their deterministic ids.
COLLECTION = "process_knowledge"
NAMESPACE = uuid.UUID("c0c0c0c0-c0c0-c0c0-c0c0-c0c0c0c0c0c0")
DISTANCE = "Cosine"
EMBED_FIELDS = ("name", "condition", "action", "scenario", "standard_behavior")

# ---------------------------------------------------------------------------
# Shared with server.py: configuration errors, the offline embedding model
# (EMBEDDING_MODEL_DIR), credentials from files (QDRANT_API_KEY_FILE) and
# where the key may be sent (QDRANT_API_KEY_ALLOWED_HOSTS).
#
# An identical copy of the block in server.py (the Docker image ships
# server.py alone, so it is copied, not imported); the offline tests assert
# the two copies have the same source. server.py's secret_setting() is not
# copied: ingest reads its key with read_secret() directly (QDRANT_API_KEY).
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


QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
# From QDRANT_API_KEY, or the file QDRANT_API_KEY_FILE names. A bad file is
# held as QDRANT_API_KEY_ERROR: main() returns 2 on it and headers() refuses
# to build a request without the key. The error is only ever the ConfigError
# read_secret() raised, whose message names the setting and never holds the
# value, so main() can print it; the key is kept apart from it, never packed
# into one value with it.
QDRANT_API_KEY_ERROR: ConfigError | None = None
try:
    QDRANT_API_KEY: str | None = read_secret("QDRANT_API_KEY")
except ConfigError as _exc:
    QDRANT_API_KEY = None
    QDRANT_API_KEY_ERROR = _exc
# The hosts the key may go to, or None when it is not host-checked (a key from
# QDRANT_API_KEY with QDRANT_API_KEY_ALLOWED_HOSTS unset).
QDRANT_API_KEY_HOSTS = qdrant_key_hosts("QDRANT_API_KEY")
EMBEDDING_MODEL = os.environ.get(
    "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"
)
# Opt-in: load the model from this directory and never download it.
EMBEDDING_MODEL_DIR = os.environ.get("EMBEDDING_MODEL_DIR") or None

_embedder = None


def headers() -> dict[str, str]:
    if QDRANT_API_KEY_ERROR is not None:
        # Never send a Qdrant request without the key the operator configured.
        raise ConfigError(str(QDRANT_API_KEY_ERROR))
    h = {"Content-Type": "application/json"}
    if QDRANT_API_KEY:
        h["api-key"] = QDRANT_API_KEY
    return h


def embed(text: str) -> list[float]:
    """Embed text with the same model and normalization the server uses."""
    global _embedder
    if _embedder is None:
        if EMBEDDING_MODEL_DIR:
            _embedder = load_offline_embedder(EMBEDDING_MODEL, EMBEDDING_MODEL_DIR)
        else:
            from fastembed import TextEmbedding

            _embedder = TextEmbedding(model_name=EMBEDDING_MODEL)
    # fastembed mean-pools and L2-normalizes internally, matching the server's
    # previous SentenceTransformer(..., normalize_embeddings=True) output.
    return next(iter(_embedder.embed([text]))).tolist()


def point_id(domain: str, record_id: str) -> str:
    """Deterministic point id — identical derivation to server.q_lookup()."""
    return str(uuid.uuid5(NAMESPACE, f"process_knowledge://{domain}/{record_id}"))


def embedding_text(record: dict[str, Any]) -> str:
    """Build the text that represents a record in vector space.

    server.embedding_text() is an identical copy, used by process_validate to
    embed a candidate before it searches for duplicates, so a candidate scores
    against stored records like for like whatever its knowledge type. The
    offline tests assert the two agree.
    """
    parts: list[Any] = [record.get(field) for field in EMBED_FIELDS]
    if isinstance(record.get("steps"), list):
        parts.extend(str(s) for s in record["steps"])
    return " ".join(str(p) for p in parts if p).strip()


def load_records(root: Path) -> list[tuple[dict[str, Any], str]]:
    """Load (record, source_file) pairs from every YAML file under root."""
    out: list[tuple[dict[str, Any], str]] = []
    files = sorted(
        p
        for p in list(root.glob("*.yaml")) + list(root.glob("*.yml"))
        if not p.name.startswith("_")
    )
    if not files:
        raise SystemExit(f"no knowledge YAML files found in {root}")

    for path in files:
        data = yaml.safe_load(path.read_text()) or {}
        records = data.get("records")
        if not isinstance(records, list):
            print(f"  skip {path.name}: no 'records' list", file=sys.stderr)
            continue
        for rec in records:
            if not isinstance(rec, dict):
                print(f"  skip a non-mapping entry in {path.name}", file=sys.stderr)
                continue
            out.append((rec, path.name))
    return out


def validate(record: dict[str, Any], source_file: str) -> list[str]:
    """Check the fields the server's payload contract depends on."""
    problems = []
    for field in ("id", "domain", "knowledge_type", "name"):
        if not record.get(field):
            problems.append(f"{source_file}: record missing '{field}': {record!r:.120}")
    if not embedding_text(record):
        problems.append(
            f"{source_file}: record {record.get('id')!r} has no embeddable text "
            "(needs at least one of name/condition/action/scenario/"
            "standard_behavior/steps)"
        )
    return problems


def collection_exists() -> bool:
    r = qdrant_request(
        "get", f"{QDRANT_URL}/collections/{COLLECTION}", headers(), QDRANT_API_KEY_HOSTS,
        timeout=30,
    )
    return r.status_code == 200


def create_collection(recreate: bool) -> None:
    if collection_exists():
        if not recreate:
            print(f"collection '{COLLECTION}' already exists — reusing it")
            return
        print(f"deleting existing collection '{COLLECTION}'")
        qdrant_request(
            "delete", f"{QDRANT_URL}/collections/{COLLECTION}", headers(),
            QDRANT_API_KEY_HOSTS, timeout=60,
        ).raise_for_status()

    # Measure the dimension from the configured model rather than hard-coding
    # 384: a different EMBEDDING_MODEL otherwise produced a collection whose
    # size rejected every upsert.
    vector_size = len(embed("dimension probe"))
    print(f"creating collection '{COLLECTION}' ({vector_size}-dim, {DISTANCE})")
    r = qdrant_request(
        "put", f"{QDRANT_URL}/collections/{COLLECTION}",
        headers(), QDRANT_API_KEY_HOSTS,
        json={"vectors": {"size": vector_size, "distance": DISTANCE}},
        timeout=60,
    )
    r.raise_for_status()

    # process_lookup filters on the payload `id` field and process_query filters
    # on `domain`; both need a payload index to match reliably at scale.
    for field in ("id", "domain"):
        r = qdrant_request(
            "put", f"{QDRANT_URL}/collections/{COLLECTION}/index",
            headers(), QDRANT_API_KEY_HOSTS,
            json={"field_name": field, "field_schema": "keyword"},
            timeout=60,
        )
        if r.status_code >= 300:
            # A failed index used to be ignored. The collection now exists, so
            # a plain re-run would reuse it and skip index creation: say so.
            raise SystemExit(
                f"creating the '{field}' payload index failed: HTTP "
                f"{r.status_code}. Fix the cause, then re-run with --recreate."
            )


def build_points(
    pairs: list[tuple[dict[str, Any], str]],
) -> list[dict[str, Any]]:
    points = []
    for record, source_file in pairs:
        domain = record["domain"]
        record_id = record["id"]
        points.append(
            {
                "id": point_id(domain, record_id),
                "vector": embed(embedding_text(record)),
                "payload": {
                    "id": record_id,
                    "domain": domain,
                    "knowledge_type": record["knowledge_type"],
                    "name": record["name"],
                    "status": record.get("status", "active"),
                    "tags": record.get("tags", []),
                    "source_file": source_file,
                    "record": record,
                },
            }
        )
    return points


def upsert(points: list[dict[str, Any]], batch_size: int = 64) -> None:
    for i in range(0, len(points), batch_size):
        batch = points[i : i + batch_size]
        r = qdrant_request(
            "put", f"{QDRANT_URL}/collections/{COLLECTION}/points?wait=true",
            headers(), QDRANT_API_KEY_HOSTS,
            json={"points": batch},
            timeout=120,
        )
        r.raise_for_status()
        print(f"  upserted {i + len(batch)}/{len(points)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create and populate the process_knowledge Qdrant collection."
    )
    parser.add_argument(
        "--knowledge-root",
        default=os.environ.get("KNOWLEDGE_ROOT", "examples/knowledge"),
        help="directory of knowledge YAML files (default: examples/knowledge)",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="delete and recreate the collection before ingesting",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse and validate records, print the plan, contact no server",
    )
    args = parser.parse_args(argv)

    if QDRANT_API_KEY_ERROR is not None:
        print(f"configuration error: {QDRANT_API_KEY_ERROR}", file=sys.stderr)
        return 2
    if QDRANT_API_KEY and QDRANT_API_KEY_HOSTS is not None:
        # A host-checked key with a QDRANT_URL it may not go to: stop before
        # any work, --dry-run included, as for a bad key file.
        try:
            check_qdrant_url(QDRANT_URL, QDRANT_API_KEY_HOSTS)
        except ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2

    root = Path(args.knowledge_root)
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2

    pairs = load_records(root)
    problems = [p for rec, src in pairs for p in validate(rec, src)]
    if problems:
        print("validation failed:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1

    print(f"loaded {len(pairs)} records from {root}")

    if args.dry_run:
        print("\ndry run — nothing will be written. Planned points:\n")
        for record, source_file in pairs:
            print(
                f"  {point_id(record['domain'], record['id'])}  "
                f"{record['id']:<16} {record['knowledge_type']:<14} "
                f"{record['domain']}  ({source_file})"
            )
        return 0

    if EMBEDDING_MODEL_DIR:
        # Load the model before the first Qdrant request, so a directory that
        # cannot work stops the run before anything is written.
        try:
            embed("startup check")
        except ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2

    create_collection(recreate=args.recreate)
    print(f"embedding {len(pairs)} records with {EMBEDDING_MODEL}")
    points = build_points(pairs)
    upsert(points)
    print(f"\ndone — {len(points)} records in '{COLLECTION}' at {QDRANT_URL}")
    print("verify with: python server.py query '{\"query\":\"ssh\",\"limit\":3}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
