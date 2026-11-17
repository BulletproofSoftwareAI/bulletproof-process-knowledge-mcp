"""fetch_model.py --dest and --generate-manifest are safely repeatable.

Review finding (MEDIUM, fetch_model.py:330): after a completed run, or a kill
right after the final rename, a rerun exited 1 because the destination
existed, and a SIGKILL earlier on left `.partial-*` staging directories
forever. Now a rerun verifies an existing destination (exit 0 when it matches,
non-zero and untouched when it does not), removes stale staging this tool
owns, and publishes with an atomic no-replace rename.

The kill-point sweep runs fetch_model.py in a child process that SIGKILLs
itself at each point (nothing in the tool gets to clean up), then reruns it.
No test reaches the network: downloads come from a fake session.

Run with:  python -m pytest
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0123456789abcdef0123456789abcdef01234567"
FILES = {
    "config.json": b'{"pad_token_id": 1}',
    "model.onnx": bytes(range(256)) * 40,
    "special_tokens_map.json": b'{"unk_token": "[UNK]"}',
    "tokenizer.json": b'{"version": "1.0"}' * 10,
    "tokenizer_config.json": b'{"model_max_length": 32}',
}

_counter = 0


def _load():
    global _counter
    _counter += 1
    name = f"_pk_fetch_rerun_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "fetch_model.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fm():
    return _load()


def _manifest() -> dict:
    entries = [{"name": n, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()}
               for n, b in sorted(FILES.items())]
    return {
        "manifest_version": 1,
        "model": "sentence-transformers/all-MiniLM-L6-v2",
        "source": {"endpoint": "https://huggingface.co", "repo": "Qdrant/all-MiniLM-L6-v2-onnx",
                   "revision": REVISION},
        "total_size": sum(e["size"] for e in entries),
        "files": entries,
    }


def _url(name: str) -> str:
    return f"https://huggingface.co/Qdrant/all-MiniLM-L6-v2-onnx/resolve/{REVISION}/{name}"


class FakeResponse:
    def __init__(self, url, body, status=200):
        self.url, self._body, self.status_code, self.headers = url, body, status, {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), 64):
            yield self._body[i : i + 64]

    def json(self):
        return json.loads(self._body)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class FakeSession:
    def __init__(self, routes=None):
        self.routes = {_url(n): b for n, b in FILES.items()} if routes is None else routes
        self.requests: list[str] = []
        self.headers: dict = {}

    def get(self, url, **kwargs):
        self.requests.append(url)
        body = self.routes.get(url)
        return FakeResponse(url, b"not found", 404) if body is None else FakeResponse(url, body)

    def close(self):
        pass


@pytest.fixture
def work(tmp_path):
    """(manifest path, destination) in a directory of their own."""
    root = Path(os.path.realpath(tmp_path))
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps(_manifest()))
    parent = root / "models"
    parent.mkdir()
    return manifest, parent / "out"


def _run(fm, manifest: Path, dest: Path, session: FakeSession, monkeypatch) -> int:
    monkeypatch.setattr(fm, "_new_session", lambda: session)
    return fm.main(["--dest", str(dest), "--manifest", str(manifest)])


def _staging(parent: Path) -> list[str]:
    return sorted(p.name for p in parent.iterdir() if ".partial-" in p.name or ".tmp-" in p.name)


def _snapshot(dest: Path) -> dict:
    snap = {".": os.lstat(dest).st_mtime_ns}
    for p in sorted(dest.iterdir()):
        st = os.lstat(p)
        snap[p.name] = (st.st_mtime_ns, st.st_ctime_ns, p.read_bytes())
    return snap


# ---------------------------------------------------------------------------
# Rerun on an existing destination
# ---------------------------------------------------------------------------
class TestRerun:
    def test_a_valid_destination_exits_0_and_writes_nothing(self, fm, work, monkeypatch, capsys):
        manifest, dest = work
        assert _run(fm, manifest, dest, FakeSession(), monkeypatch) == 0
        before = _snapshot(dest)
        listing = sorted(os.listdir(dest.parent))
        parent_mtime = os.lstat(dest.parent).st_mtime_ns
        session = FakeSession()
        capsys.readouterr()
        assert _run(_load(), manifest, dest, session, monkeypatch) == 0
        assert session.requests == []
        assert _snapshot(dest) == before
        assert sorted(os.listdir(dest.parent)) == listing
        assert os.lstat(dest.parent).st_mtime_ns == parent_mtime
        assert "already" in capsys.readouterr().out

    def test_a_corrupted_destination_exits_1_and_changes_nothing(self, fm, work, monkeypatch, capsys):
        manifest, dest = work
        assert _run(fm, manifest, dest, FakeSession(), monkeypatch) == 0
        target = dest / "model.onnx"
        os.chmod(target, 0o644)
        data = bytearray(target.read_bytes())
        data[0] ^= 0xFF
        target.write_bytes(bytes(data))
        os.chmod(target, 0o444)
        before = _snapshot(dest)
        listing = sorted(os.listdir(dest.parent))
        session = FakeSession()
        capsys.readouterr()
        assert _run(_load(), manifest, dest, session, monkeypatch) == 1
        err = capsys.readouterr().err
        assert "does not match" in err and "model.onnx" in err
        assert session.requests == []
        assert _snapshot(dest) == before
        assert sorted(os.listdir(dest.parent)) == listing

    def test_verify_stays_read_only_and_leaves_staging_alone(self, fm, work, monkeypatch):
        manifest, dest = work
        assert _run(fm, manifest, dest, FakeSession(), monkeypatch) == 0
        stale = dest.parent / ".out.partial-abcd1234"
        stale.mkdir()
        before = _snapshot(dest)
        assert _load().main(["--verify", str(dest), "--manifest", str(manifest)]) == 0
        assert stale.is_dir()
        assert _snapshot(dest) == before


# ---------------------------------------------------------------------------
# Stale staging
# ---------------------------------------------------------------------------
class TestStaleStaging:
    def test_stale_read_only_staging_is_removed(self, fm, work, monkeypatch):
        manifest, dest = work
        stale = dest.parent / ".out.partial-k3j_x9q2"
        stale.mkdir()
        (stale / "model.onnx").write_bytes(b"partial")
        os.chmod(stale / "model.onnx", 0o444)
        os.chmod(stale, 0o555)
        assert _run(fm, manifest, dest, FakeSession(), monkeypatch) == 0
        assert _staging(dest.parent) == []
        assert fm.verify_dir(dest, _manifest()) == []

    def test_only_this_tools_exact_pattern_is_touched(self, fm, work, monkeypatch, tmp_path):
        manifest, dest = work
        parent = dest.parent
        keep = [
            ".out.partial-short",          # not tempfile's 8-character suffix
            ".out.partial-abcd12345",      # 9 characters
            ".other.partial-abcd1234",     # another destination's
            "out.partial-abcd1234",        # not hidden
            ".out.partial-ABCD1234",       # tempfile never uses upper case
        ]
        for name in keep:
            (parent / name).mkdir()
            (parent / name / "f").write_text("mine")
        target = Path(os.path.realpath(tmp_path)) / "elsewhere"
        target.mkdir()
        (target / "f").write_text("not yours")
        (parent / ".out.partial-zzzzzzzz").symlink_to(target)  # a link: never followed
        assert _run(fm, manifest, dest, FakeSession(), monkeypatch) == 0
        for name in keep:
            assert (parent / name / "f").read_text() == "mine"
        assert (parent / ".out.partial-zzzzzzzz").is_symlink()
        assert (target / "f").read_text() == "not yours"

    def test_a_concurrent_run_is_refused_not_trampled(self, fm, work, monkeypatch, capsys):
        manifest, dest = work
        fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            session = FakeSession()
            assert _run(fm, manifest, dest, session, monkeypatch) == 1
            assert "another" in capsys.readouterr().err
            assert session.requests == []
        finally:
            os.close(fd)
        assert not os.path.lexists(dest)


# ---------------------------------------------------------------------------
# Atomic publish
# ---------------------------------------------------------------------------
class TestPublish:
    def test_publish_never_replaces_an_existing_directory(self, fm, tmp_path):
        root = Path(os.path.realpath(tmp_path))
        src = root / "src"
        src.mkdir()
        (src / "f").write_text("new")
        dst = root / "dst"
        dst.mkdir()  # empty: plain rename(2) would replace it
        with pytest.raises(fm.FetchError, match="appeared"):
            fm._publish(src, dst)
        assert (src / "f").read_text() == "new"
        assert dst.is_dir() and list(dst.iterdir()) == []

    def test_publish_moves_into_place(self, fm, tmp_path):
        root = Path(os.path.realpath(tmp_path))
        src = root / "src"
        src.mkdir()
        (src / "f").write_text("new")
        fm._publish(src, root / "dst")
        assert (root / "dst" / "f").read_text() == "new"
        assert not os.path.lexists(src)


# ---------------------------------------------------------------------------
# Kill-point sweep
# ---------------------------------------------------------------------------
DRIVER = r'''
import hashlib, importlib.util, json, os, signal, sys
from pathlib import Path

repo, manifest, dest, source, kill_at = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("fetch_model", Path(repo) / "fetch_model.py")
fm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fm)


def die():
    os.kill(os.getpid(), signal.SIGKILL)


class Resp:
    def __init__(self, url, body):
        self.url, self.body, self.status_code, self.headers = url, body, 200, {}
    def raise_for_status(self):
        pass
    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.body), 64):
            if kill_at == "mid_download" and i > 0 and self.url.endswith("/model.onnx"):
                die()
            yield self.body[i:i + 64]
    def close(self):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        pass


class Session:
    headers = {}
    def get(self, url, **kwargs):
        return Resp(url, (Path(source) / url.rsplit("/", 1)[1]).read_bytes())
    def close(self):
        pass


fm._new_session = Session
if kill_at == "before_download":
    fm._stream = lambda *a, **k: die()
elif kill_at == "after_verify":
    real_verify = fm.verify_dir
    def verify(directory, m):
        out = real_verify(directory, m)
        if Path(directory).name.startswith("."):
            die()
        return out
    fm.verify_dir = verify
elif kill_at in ("before_rename", "after_rename"):
    real_publish = fm._publish
    def publish(src, dst):
        if kill_at == "before_rename":
            die()
        real_publish(src, dst)
        die()
    fm._publish = publish
sys.exit(fm.main(["--dest", dest, "--manifest", manifest]))
'''

KILL_POINTS = ["before_download", "mid_download", "after_verify", "before_rename", "after_rename"]


@pytest.mark.parametrize("kill_at", KILL_POINTS)
def test_a_kill_then_a_rerun_ends_verified_with_no_staging(kill_at, work, tmp_path, monkeypatch):
    manifest, dest = work
    root = Path(os.path.realpath(tmp_path))
    source = root / "source"
    source.mkdir()
    for name, data in FILES.items():
        (source / name).write_bytes(data)
    driver_dir = root / "driver"
    driver_dir.mkdir()
    driver = driver_dir / "kill_driver.py"
    driver.write_text(DRIVER)
    child = subprocess.run(
        [sys.executable, "-I", str(driver), str(REPO_ROOT), str(manifest), str(dest), str(source), kill_at],
        capture_output=True, text=True, timeout=120,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    if kill_at == "after_rename":
        assert _staging(dest.parent) == []
    else:
        assert not os.path.lexists(dest)

    session = FakeSession()
    assert _run(_load(), manifest, dest, session, monkeypatch) == 0
    fm = _load()
    assert fm.verify_dir(dest, _manifest()) == []
    assert _staging(dest.parent) == []
    if kill_at == "after_rename":
        assert session.requests == []  # recognised, not fetched again
    assert stat.S_IMODE(os.lstat(dest).st_mode) == 0o555


# ---------------------------------------------------------------------------
# --generate-manifest
# ---------------------------------------------------------------------------
TREE_URL = ("https://huggingface.co/api/models/Qdrant/all-MiniLM-L6-v2-onnx/tree/"
            f"{REVISION}?recursive=true")


def _tree() -> bytes:
    return json.dumps([{"type": "file", "path": n, "size": len(b)} for n, b in FILES.items()]).encode()


class TestGenerateRerun:
    def _routes(self):
        routes = {_url(n): b for n, b in FILES.items()}
        routes[TREE_URL] = _tree()
        return routes

    def test_stale_debris_is_removed_and_downloads_stay_beside_the_output(
        self, fm, tmp_path, monkeypatch
    ):
        root = Path(os.path.realpath(tmp_path))
        out = root / "generated.json"
        (root / ".generated.json.tmp-abcd1234").write_text("{")
        stale = root / ".generated.json.partial-abcd1234"
        stale.mkdir()
        (stale / "model.onnx").write_bytes(b"x")
        # Nothing may go to the system temporary directory.
        monkeypatch.setattr(fm.tempfile, "tempdir", str(root / "no-such-dir"))
        fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION, out,
                             session=FakeSession(self._routes()))
        assert fm.load_manifest(out) == _manifest()
        assert sorted(p.name for p in root.iterdir()) == ["generated.json"]

    def test_a_second_run_succeeds_and_leaves_nothing(self, fm, tmp_path):
        root = Path(os.path.realpath(tmp_path))
        out = root / "generated.json"
        for _ in range(2):
            _load().generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION, out,
                                      session=FakeSession(self._routes()))
        assert sorted(p.name for p in root.iterdir()) == ["generated.json"]

    def test_a_failed_run_leaves_nothing(self, fm, tmp_path):
        root = Path(os.path.realpath(tmp_path))
        routes = self._routes()
        routes[_url("model.onnx")] = b"short"
        with pytest.raises(fm.FetchError):
            fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION,
                                 root / "generated.json", session=FakeSession(routes))
        assert list(root.iterdir()) == []
