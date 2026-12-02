#!/usr/bin/env python3
"""Fetch the embedding model for an offline image, and verify it.

The server and ingest.py can load the embedding model from a directory
(EMBEDDING_MODEL_DIR) instead of downloading it at run time. This tool fills
that directory at image build time and checks it at start, against
model-manifest.json, which is committed next to it: the model, the pinned
Hugging Face commit it comes from, and the name, size and SHA-256 digest of
every file.

Usage:
    python fetch_model.py --dest DIR      download into DIR; if DIR exists, verify it
                                          instead (exit 0 if it matches, 1 if not)
    python fetch_model.py --verify DIR    exit 0 only if DIR matches the manifest
    python fetch_model.py --generate-manifest FILE --revision COMMIT
                                          maintainer step: write a new manifest

Options:
    --manifest FILE   manifest to use (default: model-manifest.json beside this file)
    --model NAME      model for --generate-manifest
                      (default sentence-transformers/all-MiniLM-L6-v2)

Exit status: 0 success, 1 a download failed or the directory does not match,
2 the manifest or the command line is invalid.

--dest downloads exactly the manifest's files into a staging directory beside
DIR, checks each one's size and digest while it streams (a file larger than the
manifest says is cut off), checks the whole directory again, makes it
read-only, and only then renames it to DIR, in one step that never replaces
anything already there. On any failure nothing is left behind; staging a
killed run left (.DIR.partial-XXXXXXXX beside DIR, a real directory owned by
this user) is removed by the next run, which holds a lock on DIR's parent so
two runs never trample each other. A rerun on an existing DIR fetches nothing:
it exits 0 when DIR matches the manifest and 1, leaving DIR as it is, when it
does not. It sends no credentials (no Hugging Face token, no ~/.netrc entry).
--verify needs only the standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

DEFAULT_MANIFEST = Path(__file__).resolve().with_name("model-manifest.json")
DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DEFAULT_ENDPOINT = "https://huggingface.co"

# The files fastembed itself downloads for a model, besides its model_file and
# additional_files (allow_patterns in fastembed/common/model_management.py,
# fastembed 0.9.1). A repo need not have all of them.
FASTEMBED_BASE_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "preprocessor_config.json",
)
# The files server.py requires in EMBEDDING_MODEL_DIR besides the model's own
# (OFFLINE_MODEL_FILES there); a repo lacking one cannot serve offline.
REQUIRED_FILES = (
    "config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)

MAX_MANIFEST_BYTES = 1 << 20
_CHUNK = 1 << 20
# (connect, read) seconds for each request.
_TIMEOUT = (10, 60)
# Redirect hops followed per file (Hugging Face uses one, to its CDN).
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Modes of what --dest publishes and --generate-manifest writes. Both are
# public data (a published model and the digests of its files), and they are
# read by a different user from the one that wrote them: the model directory
# is filled at image build time by its owner and read at run time by the
# unprivileged service user, which must not own it (docs/ADMINISTRATOR.md).
# Read access for others is therefore required. No one may write the model,
# so it cannot change after --verify; only the owner may write the manifest.
PUBLISHED_FILE_MODE = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH  # 0o444
PUBLISHED_DIR_MODE = PUBLISHED_FILE_MODE | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH  # 0o555
MANIFEST_FILE_MODE = PUBLISHED_FILE_MODE | stat.S_IWUSR  # 0o644

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_REVISION = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ENDPOINT = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?")


class ManifestError(ValueError):
    """The manifest (or a request to write one) is malformed."""


class FetchError(RuntimeError):
    """A download failed or did not match the manifest."""


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _exact_keys(obj: Any, keys: set[str], where: str) -> None:
    if not isinstance(obj, dict):
        raise ManifestError(f"{where} must be an object")
    if set(obj) != keys:
        raise ManifestError(f"{where} must have exactly the keys {sorted(keys)}, has {sorted(obj)}")


def validate_manifest(manifest: Any) -> dict:
    """Check every field; raise ManifestError on the first problem."""
    _exact_keys(manifest, {"manifest_version", "model", "source", "total_size", "files"}, "manifest")
    if manifest["manifest_version"] != 1 or not _is_int(manifest["manifest_version"]):
        raise ManifestError("manifest_version must be 1")
    if not isinstance(manifest["model"], str) or not manifest["model"]:
        raise ManifestError("model must be a non-empty string")

    source = manifest["source"]
    _exact_keys(source, {"endpoint", "repo", "revision"}, "source")
    if not isinstance(source["endpoint"], str) or not _ENDPOINT.fullmatch(source["endpoint"]):
        raise ManifestError("source.endpoint must be an https:// origin with no path")
    if not isinstance(source["repo"], str) or not _REPO.fullmatch(source["repo"]):
        raise ManifestError("source.repo must look like owner/name")
    if not isinstance(source["revision"], str) or not _REVISION.fullmatch(source["revision"]):
        raise ManifestError("source.revision must be a 40-character commit id, not a branch or tag")

    files = manifest["files"]
    if not isinstance(files, list) or not files:
        raise ManifestError("files must be a non-empty list")
    seen: set[str] = set()
    for i, entry in enumerate(files):
        _exact_keys(entry, {"name", "size", "sha256"}, f"files[{i}]")
        name = entry["name"]
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ManifestError(
                f"files[{i}].name {name!r} must be a plain file name (no directory, not hidden)"
            )
        if name in seen:
            raise ManifestError(f"files[{i}].name {name!r} is listed twice")
        seen.add(name)
        if not _is_int(entry["size"]) or entry["size"] < 0:
            raise ManifestError(f"files[{i}].size must be a non-negative integer")
        if not isinstance(entry["sha256"], str) or not _SHA256.fullmatch(entry["sha256"]):
            raise ManifestError(f"files[{i}].sha256 must be 64 lowercase hex digits")

    total = sum(entry["size"] for entry in files)
    if not _is_int(manifest["total_size"]) or manifest["total_size"] != total:
        raise ManifestError(f"total_size must equal the sum of the file sizes ({total})")
    return manifest


def load_manifest(path: Path | str) -> dict:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc.strerror}") from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest {path} is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"manifest {path} is not valid JSON: {exc}") from None
    return validate_manifest(manifest)


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def _open_nofollow(path: Path) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise FetchError("this platform lacks O_NOFOLLOW; refusing to read model files")
    return os.open(path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))


def _check_file(path: Path, entry: dict) -> list[str]:
    name = entry["name"]
    try:
        fd = _open_nofollow(path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            return [f"{name}: is a symbolic link"]
        return [f"{name}: cannot open: {exc.strerror}"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return [f"{name}: not a regular file"]
        if st.st_mode & 0o022:
            return [f"{name}: mode {stat.S_IMODE(st.st_mode):04o} is group- or other-writable"]
        if st.st_size != entry["size"]:
            return [f"{name}: size {st.st_size} bytes, the manifest says {entry['size']}"]
        digest = hashlib.sha256()
        while chunk := os.read(fd, _CHUNK):
            digest.update(chunk)
    finally:
        os.close(fd)
    if digest.hexdigest() != entry["sha256"]:
        return [f"{name}: sha256 {digest.hexdigest()} does not match the manifest's {entry['sha256']}"]
    return []


def verify_dir(directory: Path | str, manifest: dict) -> list[str]:
    """Every way `directory` differs from the manifest; empty when it matches."""
    directory = Path(directory)
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return [f"{directory} does not exist"]
    except OSError as exc:
        return [f"cannot read {directory}: {exc.strerror}"]
    if stat.S_ISLNK(st.st_mode):
        return [f"{directory} is a symbolic link; name the directory itself"]
    if not stat.S_ISDIR(st.st_mode):
        return [f"{directory} is not a directory"]

    problems = []
    if st.st_mode & 0o022:
        problems.append(f"{directory}: mode {stat.S_IMODE(st.st_mode):04o} is group- or other-writable")
    expected = {entry["name"]: entry for entry in manifest["files"]}
    present = set(os.listdir(directory))
    problems += [f"{name}: not in the manifest" for name in sorted(present - set(expected))]
    for name, entry in sorted(expected.items()):
        if name not in present:
            problems.append(f"{name}: missing")
        else:
            problems.extend(_check_file(directory / name, entry))
    return problems


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def _no_credentials(request):
    """Session auth that adds nothing; it also stops requests reading ~/.netrc."""
    return request


def _new_session():
    import requests

    session = requests.Session()
    # trust_env would let requests add ~/.netrc credentials, on redirects too;
    # keep only the two environment settings a build may need.
    session.trust_env = False
    session.auth = _no_credentials
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        session.proxies = {"https": proxy}
    ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
    if ca_bundle:
        session.verify = ca_bundle
    session.headers["User-Agent"] = "bulletproof-process-knowledge-mcp-fetch-model"
    return session


def _file_url(source: dict, name: str) -> str:
    return f"{source['endpoint']}/{source['repo']}/resolve/{source['revision']}/{name}"


def _get(session, url: str, name: str, stream: bool):
    """GET url, following redirects one hop at a time; every hop must be https.

    requests' own redirect handling only lets the final URL be checked, so a
    hop through plain http would go unnoticed; it is turned off and each
    Location is checked before it is requested, up to MAX_REDIRECTS hops.
    """
    for _ in range(MAX_REDIRECTS + 1):
        if not url.startswith("https://"):
            raise FetchError(f"{name}: refusing {url}: every request and redirect must be https")
        try:
            response = session.get(url, stream=stream, timeout=_TIMEOUT, allow_redirects=False)
        except Exception as exc:
            raise FetchError(f"{name}: download failed: {type(exc).__name__}: {exc}") from None
        if response.status_code not in _REDIRECT_STATUSES:
            return response
        location = response.headers.get("Location")
        response.close()
        if not location:
            raise FetchError(f"{name}: HTTP {response.status_code} redirect from {url} has no Location")
        url = urljoin(url, location)
    raise FetchError(f"{name}: more than {MAX_REDIRECTS} redirects")


def _stream(session, url: str, path: Path, name: str, max_size: int) -> tuple[int, str]:
    """Download url into the new file path; return (size, sha256). At most max_size bytes."""
    response = _get(session, url, name, stream=True)
    with response:
        if not str(response.url).startswith("https://"):
            raise FetchError(f"{name}: redirected to {response.url}, which is not https")
        try:
            response.raise_for_status()
        except Exception as exc:
            raise FetchError(f"{name}: download failed: {exc}") from None
        digest = hashlib.sha256()
        size = 0
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as out:
            try:
                for chunk in response.iter_content(chunk_size=_CHUNK):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_size:
                        raise FetchError(f"{name}: the server sent more than {max_size} bytes")
                    digest.update(chunk)
                    out.write(chunk)
            except FetchError:
                raise
            except Exception as exc:
                raise FetchError(f"{name}: download failed: {type(exc).__name__}: {exc}") from None
    return size, digest.hexdigest()


def _remove_tree(path: Path) -> None:
    if not path.exists():
        return
    os.chmod(path, 0o700)  # a finished staging dir is read-only
    shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------------------
# Staging beside the destination: one run at a time, stale staging removed,
# an atomic no-replace publish.
# ---------------------------------------------------------------------------

# What tempfile.mkdtemp/mkstemp append to a prefix: 8 characters from
# "abcdefghijklmnopqrstuvwxyz0123456789_" (CPython's _RandomNameSequence).
_TEMPFILE_SUFFIX = "[a-z0-9_]{8}"
# Linux renameat2(2) and macOS renamex_np(2) flags: fail if the target exists.
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCL = 0x00000004


def _staging_name(base: str, kind: str) -> re.Pattern:
    """The exact names this tool gives its staging beside `base`:
    .<base>.partial-XXXXXXXX (directories) and .<base>.tmp-XXXXXXXX (files)."""
    return re.compile(re.escape(f".{base}.{kind}-") + _TEMPFILE_SUFFIX)


@contextlib.contextmanager
def _exclusive(parent: Path):
    """Hold an exclusive flock(2) on the directory `parent` for one run.

    A second fetch_model.py writing into the same directory is refused rather
    than allowed to remove the first one's staging. The lock goes with the
    process, a kill included, and leaves nothing on disk.
    """
    import fcntl

    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise FetchError(f"{parent} cannot be opened as a directory: {exc.strerror}") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FetchError(
                f"another fetch_model.py run is using {parent}; try again when it has finished"
            ) from None
        yield fd
    finally:
        os.close(fd)


def _remove_stale(parent_fd: int, parent: Path, base: str) -> None:
    """Remove the staging a killed run of this tool left in `parent` for `base`.

    Only entries named exactly as _staging_name() makes them, that are not
    symbolic links (opened with O_NOFOLLOW relative to the locked parent),
    that are the kind this tool creates there (a directory for "partial", a
    regular file for "tmp") and that belong to this user. Anything else is
    left alone. Called with _exclusive() held, so no live run's staging can
    be among them.
    """
    if not shutil.rmtree.avoids_symlink_attacks:
        raise FetchError("this platform cannot remove a directory without following links; "
                         "refusing to clean up staging")
    kinds = {"partial": _staging_name(base, "partial"), "tmp": _staging_name(base, "tmp")}
    for name in sorted(os.listdir(parent_fd)):
        kind = next((k for k, pattern in kinds.items() if pattern.fullmatch(name)), None)
        if kind is None:
            continue
        is_dir = kind == "partial"
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(name, flags | (os.O_DIRECTORY if is_dir else 0), dir_fd=parent_fd)
        except OSError:
            continue  # a symbolic link, or not the kind of entry this tool creates
        try:
            st = os.fstat(fd)
            ours = st.st_uid == os.getuid() and (
                stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode)
            )
            if ours and is_dir:
                os.fchmod(fd, 0o700)  # finished staging is read-only
        finally:
            os.close(fd)
        if not ours:
            continue
        try:
            if is_dir:
                shutil.rmtree(name, dir_fd=parent_fd)
            else:
                os.unlink(name, dir_fd=parent_fd)
        except OSError as exc:
            raise FetchError(f"cannot remove stale staging {parent / name}: {exc.strerror}") from None
        print(f"fetch_model: removed stale staging {parent / name}", file=sys.stderr)


def _rename_noreplace(src: Path, dst: Path) -> None:
    """rename(2) that fails, atomically, with FileExistsError if dst exists.

    renameat2(RENAME_NOREPLACE) on Linux, renamex_np(RENAME_EXCL) on macOS.
    Where neither is available, or the filesystem lacks the flag, an lexists()
    check then rename(2): that never replaces a file or a non-empty directory,
    but could replace an empty directory created in between.
    """
    import ctypes

    s, d = os.fsencode(src), os.fsencode(dst)
    rc = None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            fn = libc.renameat2
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            fn.restype = ctypes.c_int
            rc = fn(_AT_FDCWD, s, _AT_FDCWD, d, _RENAME_NOREPLACE)
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            fn = libc.renamex_np
            fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            fn.restype = ctypes.c_int
            rc = fn(s, d, _RENAME_EXCL)
    except OSError:
        rc = None
    if rc == 0:
        return
    if rc is not None:
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dst))
        if err not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(err, os.strerror(err), str(dst))
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
    os.rename(src, dst)


def _publish(staging: Path, dest: Path) -> None:
    """Move the verified staging directory to dest in one step that never
    replaces anything at dest, then fsync the parent so the rename is durable."""
    try:
        _rename_noreplace(staging, dest)
    except FileExistsError:
        raise FetchError(f"{dest} appeared while fetching; not replacing it") from None
    except OSError as exc:
        raise FetchError(f"cannot move the verified download to {dest}: {exc.strerror}") from None
    fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fetch(manifest: dict, dest: Path | str, session=None) -> bool:
    """Download the manifest's files into the new directory dest, verified.

    Returns True when it downloaded, False when dest already existed and
    matched the manifest (nothing is fetched or written then). An existing
    dest that does not match raises FetchError and is left as it is.
    """
    dest = Path(dest)
    if not dest.parent.is_dir():
        raise FetchError(f"{dest.parent} is not a directory")
    with _exclusive(dest.parent) as parent_fd:
        _remove_stale(parent_fd, dest.parent, dest.name)
        if os.path.lexists(dest):
            problems = verify_dir(dest, manifest)
            if problems:
                raise FetchError(
                    f"{dest} exists but does not match the manifest, so it is left as it is "
                    "(remove it to fetch again): " + "; ".join(problems)
                )
            return False
        own_session = session is None
        if own_session:
            session = _new_session()
        staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}.partial-", dir=dest.parent))
        try:
            for entry in manifest["files"]:
                name = entry["name"]
                size, sha = _stream(session, _file_url(manifest["source"], name), staging / name,
                                    name, entry["size"])
                if size != entry["size"]:
                    raise FetchError(f"{name}: got {size} bytes, the manifest says {entry['size']}")
                if sha != entry["sha256"]:
                    raise FetchError(f"{name}: sha256 {sha} does not match the manifest's {entry['sha256']}")
            problems = verify_dir(staging, manifest)
            if problems:
                raise FetchError("; ".join(problems))
            for entry in manifest["files"]:
                os.chmod(staging / entry["name"], PUBLISHED_FILE_MODE)
            os.chmod(staging, PUBLISHED_DIR_MODE)
            _publish(staging, dest)
        except BaseException:
            _remove_tree(staging)
            raise
        finally:
            if own_session:
                session.close()
    return True


# ---------------------------------------------------------------------------
# Generate (maintainer step)
# ---------------------------------------------------------------------------


def _model_description(model: str) -> dict:
    try:
        from fastembed import TextEmbedding
    except ImportError:
        raise ManifestError("--generate-manifest needs fastembed installed") from None
    for description in TextEmbedding.list_supported_models():
        if description["model"].lower() == model.lower():
            return description
    raise ManifestError(f"{model!r} is not a model fastembed supports")


def generate_manifest(model: str, revision: str, out: Path | str, session=None,
                      endpoint: str = DEFAULT_ENDPOINT) -> dict:
    """Download the model's files at `revision`, hash them, write the manifest to `out`."""
    if not _REVISION.fullmatch(revision or ""):
        raise ManifestError("--revision must be a 40-character commit id, not a branch or tag")
    description = _model_description(model)
    repo = description["sources"].get("hf")
    if not repo:
        raise ManifestError(f"{model} has no Hugging Face source in fastembed")
    own_files = [description["model_file"], *description.get("additional_files", [])]
    wanted = set(FASTEMBED_BASE_FILES) | set(own_files)
    required = set(REQUIRED_FILES) | set(own_files)
    nested = sorted(name for name in wanted if not _NAME.fullmatch(name))
    if nested:
        raise ManifestError(f"{model} needs files in subdirectories ({nested}); not supported")

    out = Path(out)
    if not out.parent.is_dir():
        raise FetchError(f"{out.parent} is not a directory")
    # Staging goes beside `out` (not the system temporary directory), under
    # the same lock and stale-staging rule as --dest, so a killed run leaves
    # nothing a rerun does not remove.
    with _exclusive(out.parent) as parent_fd:
        _remove_stale(parent_fd, out.parent, out.name)
        return _generate_locked(description, repo, revision, out, session, endpoint,
                                wanted, required)


def _generate_locked(description: dict, repo: str, revision: str, out: Path, session,
                     endpoint: str, wanted: set, required: set) -> dict:
    own_session = session is None
    if own_session:
        session = _new_session()
    try:
        tree_url = f"{endpoint}/api/models/{repo}/tree/{revision}?recursive=true"
        response = _get(session, tree_url, "repository listing", stream=False)
        try:
            response.raise_for_status()
            tree = response.json()
        except Exception as exc:
            raise FetchError(f"listing {repo} at {revision} failed: {exc}") from None
        listed = {
            item["path"]: item
            for item in tree
            if isinstance(item, dict) and item.get("type") == "file" and item.get("path") in wanted
        }
        missing = sorted(required - set(listed))
        if missing:
            raise FetchError(f"{repo} at {revision} lacks files offline loading needs: {missing}")

        source = {"endpoint": endpoint, "repo": repo, "revision": revision}
        entries = []
        staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.partial-", dir=out.parent))
        try:
            for name in sorted(listed):
                item = listed[name]
                size, sha = _stream(session, _file_url(source, name), staging / name, name,
                                    int(item["size"]))
                if size != item["size"]:
                    raise FetchError(f"{name}: got {size} bytes, the repo lists {item['size']}")
                lfs_oid = (item.get("lfs") or {}).get("oid")
                if lfs_oid is not None and lfs_oid != sha:
                    raise FetchError(f"{name}: sha256 {sha} differs from the repo's LFS oid {lfs_oid}")
                entries.append({"name": name, "size": size, "sha256": sha})
        finally:
            _remove_tree(staging)
    finally:
        if own_session:
            session.close()

    manifest = validate_manifest({
        "manifest_version": 1,
        "model": description["model"],
        "source": source,
        "total_size": sum(e["size"] for e in entries),
        "files": entries,
    })
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=f".{out.name}.tmp-", dir=out.parent)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest, indent=2) + "\n")
        os.chmod(tmp_path, MANIFEST_FILE_MODE)
        os.replace(tmp_path, out)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return manifest


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _summary(manifest: dict) -> str:
    total = manifest["total_size"]
    return f"{len(manifest['files'])} files, {total} bytes ({total / (1 << 20):.1f} MiB)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch the embedding model for an offline image, or verify a directory "
        "against model-manifest.json."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dest", metavar="DIR", help="download into DIR; an existing DIR is verified instead, never replaced")
    mode.add_argument("--verify", metavar="DIR", help="exit 0 only if DIR matches the manifest")
    mode.add_argument("--generate-manifest", metavar="FILE",
                      help="maintainer step: write a manifest for --model at --revision")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST),
                        help="manifest file (default: model-manifest.json beside this script)")
    parser.add_argument("--revision", help="commit id for --generate-manifest")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="model for --generate-manifest")
    args = parser.parse_args(argv)

    if args.generate_manifest:
        try:
            manifest = generate_manifest(args.model, args.revision, args.generate_manifest)
        except ManifestError as exc:
            print(f"fetch_model: {exc}", file=sys.stderr)
            return 2
        except FetchError as exc:
            print(f"fetch_model: {exc}", file=sys.stderr)
            return 1
        print(f"wrote {args.generate_manifest}: {manifest['model']} at "
              f"{manifest['source']['revision']}, {_summary(manifest)}")
        return 0

    try:
        manifest = load_manifest(args.manifest)
    except ManifestError as exc:
        print(f"fetch_model: {exc}", file=sys.stderr)
        return 2

    if args.verify:
        try:
            problems = verify_dir(args.verify, manifest)
        except FetchError as exc:
            problems = [str(exc)]
        if problems:
            for problem in problems:
                print(f"fetch_model: {args.verify}: {problem}", file=sys.stderr)
            return 1
        print(f"OK: {args.verify} matches {args.manifest} ({_summary(manifest)})")
        return 0

    try:
        fetched = fetch(manifest, args.dest)
    except FetchError as exc:
        print(f"fetch_model: {exc}", file=sys.stderr)
        return 1
    if fetched:
        print(f"fetched {manifest['model']} into {args.dest} ({_summary(manifest)})")
    else:
        print(f"already there: {args.dest} matches {args.manifest} ({_summary(manifest)}); "
              "nothing fetched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
