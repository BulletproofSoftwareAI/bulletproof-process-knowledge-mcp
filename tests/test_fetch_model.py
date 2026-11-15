"""fetch_model.py: fetch the embedding model for an image build, and verify it.

No test here reaches the network: downloads are served by a fake session from
local bytes, and socket connections are refused throughout.

Run with:  python -m pytest
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "model-manifest.json"
REVISION = "0123456789abcdef0123456789abcdef01234567"

_counter = 0


def _load(filename: str):
    global _counter
    _counter += 1
    name = f"_pk_fetch_{Path(filename).stem}_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts: list[str] = []

    def refuse(kind):
        def _refuse(*args, **kwargs):
            attempts.append(kind)
            raise OSError(f"network blocked by test: {kind}")

        return _refuse

    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", refuse("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    return attempts


@pytest.fixture
def fm():
    return _load("fetch_model.py")


# ---------------------------------------------------------------------------
# A small model and its manifest
# ---------------------------------------------------------------------------

FILES = {
    "config.json": b'{"pad_token_id": 1}',
    "model.onnx": bytes(range(256)) * 40,
    "special_tokens_map.json": b'{"unk_token": "[UNK]"}',
    "tokenizer.json": b'{"version": "1.0"}' * 10,
    "tokenizer_config.json": b'{"model_max_length": 32}',
}


def _manifest_for(files: dict[str, bytes], **source) -> dict:
    entries = [
        {"name": n, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()}
        for n, b in sorted(files.items())
    ]
    return {
        "manifest_version": 1,
        "model": "sentence-transformers/all-MiniLM-L6-v2",
        "source": {
            "endpoint": "https://huggingface.co",
            "repo": "Qdrant/all-MiniLM-L6-v2-onnx",
            "revision": REVISION,
            **source,
        },
        "total_size": sum(e["size"] for e in entries),
        "files": entries,
    }


@pytest.fixture
def manifest_path(tmp_path) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_manifest_for(FILES)))
    return path


@pytest.fixture
def model_dir(tmp_path) -> Path:
    d = tmp_path / "model"
    d.mkdir()
    for name, data in FILES.items():
        (d / name).write_bytes(data)
    return d


class FakeResponse:
    def __init__(self, url: str, body: bytes, status: int = 200, final_url: str | None = None):
        self.url = final_url or url
        self.status_code = status
        self._body = body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code} for {self.url}")

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), 7):
            yield self._body[i : i + 7]

    def json(self):
        return json.loads(self._body)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSession:
    """Serves `routes` (url -> bytes or FakeResponse); records every request."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.requests: list[tuple[str, dict]] = []
        self.auth = None
        self.headers: dict = {}

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(url, b"not found", status=404)
        if isinstance(route, FakeResponse):
            return route
        return FakeResponse(url, route)

    def close(self):
        pass


def _resolve_url(name: str, revision: str = REVISION) -> str:
    return f"https://huggingface.co/Qdrant/all-MiniLM-L6-v2-onnx/resolve/{revision}/{name}"


def _file_routes(files: dict[str, bytes] = FILES) -> dict:
    return {_resolve_url(n): b for n, b in files.items()}


# ---------------------------------------------------------------------------
# The committed manifest
# ---------------------------------------------------------------------------


class TestCommittedManifest:
    def test_it_is_valid(self, fm):
        manifest = fm.load_manifest(MANIFEST)
        assert manifest["total_size"] == sum(f["size"] for f in manifest["files"])

    def test_it_is_for_the_default_model(self, fm):
        server = _load("server.py")
        assert fm.load_manifest(MANIFEST)["model"] == server.Config.EMBEDDING_MODEL

    def test_it_pins_a_commit_not_a_branch(self, fm):
        source = fm.load_manifest(MANIFEST)["source"]
        assert len(source["revision"]) == 40
        assert source["endpoint"].startswith("https://")

    def test_it_lists_exactly_the_files_offline_loading_needs(self, fm):
        # The files server.py requires in EMBEDDING_MODEL_DIR for this model,
        # and no others: --verify refuses extras, so the two must agree.
        import fastembed

        server = _load("server.py")
        manifest = fm.load_manifest(MANIFEST)
        description = next(
            m for m in fastembed.TextEmbedding.list_supported_models()
            if m["model"] == manifest["model"]
        )
        needed = {description["model_file"], *description["additional_files"],
                  *server.OFFLINE_MODEL_FILES}
        assert {f["name"] for f in manifest["files"]} == needed
        assert manifest["source"]["repo"] == description["sources"]["hf"]


# ---------------------------------------------------------------------------
# Manifest validation
# ---------------------------------------------------------------------------


def _bad(mutate):
    m = _manifest_for(FILES)
    mutate(m)
    return m


BAD_MANIFESTS = {
    "traversal": _bad(lambda m: m["files"][0].update(name="../config.json")),
    "subdirectory": _bad(lambda m: m["files"][0].update(name="onnx/model.onnx")),
    "hidden": _bad(lambda m: m["files"][0].update(name=".config.json")),
    "duplicate": _bad(lambda m: m["files"].append(dict(m["files"][0]))),
    "negative-size": _bad(lambda m: m["files"][0].update(size=-1)),
    "bool-size": _bad(lambda m: m["files"][0].update(size=True)),
    "short-sha": _bad(lambda m: m["files"][0].update(sha256="ab" * 31)),
    "upper-sha": _bad(lambda m: m["files"][0].update(sha256="AB" * 32)),
    "http-endpoint": _bad(lambda m: m["source"].update(endpoint="http://huggingface.co")),
    "branch-revision": _bad(lambda m: m["source"].update(revision="main")),
    "bad-repo": _bad(lambda m: m["source"].update(repo="../etc")),
    "total-mismatch": _bad(lambda m: m.update(total_size=m["total_size"] + 1)),
    "unknown-key": _bad(lambda m: m.update(extra=1)),
    "unknown-file-key": _bad(lambda m: m["files"][0].update(mode="0644")),
    "no-files": _bad(lambda m: m.update(files=[], total_size=0)),
    "version": _bad(lambda m: m.update(manifest_version=2)),
}


class TestManifestValidation:
    @pytest.mark.parametrize("case", BAD_MANIFESTS)
    def test_a_bad_manifest_is_refused(self, fm, tmp_path, model_dir, case):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(BAD_MANIFESTS[case]))
        with pytest.raises(fm.ManifestError):
            fm.load_manifest(path)
        assert fm.main(["--verify", str(model_dir), "--manifest", str(path)]) == 2

    def test_not_json(self, fm, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not json")
        with pytest.raises(fm.ManifestError):
            fm.load_manifest(path)


# ---------------------------------------------------------------------------
# --verify DIR
# ---------------------------------------------------------------------------


class TestVerify:
    def _verify(self, fm, manifest_path, d) -> int:
        return fm.main(["--verify", str(d), "--manifest", str(manifest_path)])

    def test_a_matching_directory_passes(self, fm, manifest_path, model_dir, capsys):
        assert self._verify(fm, manifest_path, model_dir) == 0
        assert "OK" in capsys.readouterr().out

    def test_verify_needs_no_http_library(self, fm, manifest_path, model_dir, monkeypatch):
        monkeypatch.setitem(sys.modules, "requests", None)  # import requests -> ImportError
        assert self._verify(fm, manifest_path, model_dir) == 0

    def test_an_extra_file_fails(self, fm, manifest_path, model_dir, capsys):
        (model_dir / "vocab.txt").write_text("extra")
        assert self._verify(fm, manifest_path, model_dir) == 1
        assert "vocab.txt" in capsys.readouterr().err

    def test_a_hidden_extra_file_fails(self, fm, manifest_path, model_dir):
        (model_dir / ".DS_Store").write_text("x")
        assert self._verify(fm, manifest_path, model_dir) == 1

    def test_an_extra_subdirectory_fails(self, fm, manifest_path, model_dir):
        (model_dir / "onnx").mkdir()
        assert self._verify(fm, manifest_path, model_dir) == 1

    @pytest.mark.parametrize("name", sorted(FILES))
    def test_a_missing_file_fails(self, fm, manifest_path, model_dir, capsys, name):
        (model_dir / name).unlink()
        assert self._verify(fm, manifest_path, model_dir) == 1
        assert name in capsys.readouterr().err

    def test_a_wrong_size_fails(self, fm, manifest_path, model_dir):
        (model_dir / "config.json").write_bytes(FILES["config.json"] + b" ")
        assert self._verify(fm, manifest_path, model_dir) == 1

    def test_same_size_different_content_fails(self, fm, manifest_path, model_dir, capsys):
        data = bytearray(FILES["model.onnx"])
        data[100] ^= 0xFF
        (model_dir / "model.onnx").write_bytes(bytes(data))
        assert self._verify(fm, manifest_path, model_dir) == 1
        assert "sha256" in capsys.readouterr().err

    def test_a_symlinked_file_fails(self, fm, manifest_path, model_dir, tmp_path):
        real = tmp_path / "real.json"
        real.write_bytes(FILES["config.json"])
        (model_dir / "config.json").unlink()
        (model_dir / "config.json").symlink_to(real)
        assert self._verify(fm, manifest_path, model_dir) == 1

    def test_a_symlinked_directory_fails(self, fm, manifest_path, model_dir, tmp_path):
        link = tmp_path / "link"
        link.symlink_to(model_dir, target_is_directory=True)
        assert self._verify(fm, manifest_path, link) == 1

    def test_an_absent_directory_fails(self, fm, manifest_path, tmp_path):
        assert self._verify(fm, manifest_path, tmp_path / "absent") == 1

    def test_the_command_line_exit_status(self, manifest_path, model_dir):
        # The stack runs this at start; check the real process exit status.
        def run(d):
            return subprocess.run(
                [sys.executable, "-I", str(REPO_ROOT / "fetch_model.py"),
                 "--verify", str(d), "--manifest", str(manifest_path)],
                capture_output=True, text=True, timeout=60,
            )

        assert run(model_dir).returncode == 0
        (model_dir / "extra").write_text("x")
        assert run(model_dir).returncode == 1

    def test_the_default_manifest_is_the_committed_one(self, fm):
        assert fm.DEFAULT_MANIFEST == MANIFEST


# ---------------------------------------------------------------------------
# --dest DIR (fetch)
# ---------------------------------------------------------------------------


class TestFetch:
    def test_fetches_and_verifies_every_file(self, fm, manifest_path, tmp_path, no_network):
        session = FakeSession(_file_routes())
        dest = tmp_path / "out"
        fm.fetch(fm.load_manifest(manifest_path), dest, session=session)
        assert sorted(p.name for p in dest.iterdir()) == sorted(FILES)
        for name, data in FILES.items():
            assert (dest / name).read_bytes() == data
        assert fm.verify_dir(dest, fm.load_manifest(manifest_path)) == []
        assert sorted(url for url, _ in session.requests) == sorted(_file_routes())
        assert no_network == []

    def test_requests_have_timeouts_and_carry_no_credentials(self, fm, manifest_path, tmp_path):
        session = FakeSession(_file_routes())
        fm.fetch(fm.load_manifest(manifest_path), tmp_path / "out", session=session)
        for _, kwargs in session.requests:
            assert kwargs.get("timeout")
            assert "auth" not in kwargs and "Authorization" not in (kwargs.get("headers") or {})

    def test_fetched_files_are_read_only(self, fm, manifest_path, tmp_path):
        dest = tmp_path / "out"
        fm.fetch(fm.load_manifest(manifest_path), dest, session=FakeSession(_file_routes()))
        assert stat.S_IMODE(os.stat(dest).st_mode) == 0o555
        for p in dest.iterdir():
            assert stat.S_IMODE(os.lstat(p).st_mode) == 0o444

    def test_wrong_content_is_refused_and_nothing_is_left(self, fm, manifest_path, tmp_path):
        files = dict(FILES)
        data = bytearray(files["model.onnx"])
        data[0] ^= 0xFF
        files["model.onnx"] = bytes(data)
        with pytest.raises(fm.FetchError, match="model.onnx"):
            fm.fetch(fm.load_manifest(manifest_path), tmp_path / "out",
                     session=FakeSession(_file_routes(files)))
        assert sorted(p.name for p in tmp_path.iterdir()) == ["manifest.json"]

    def test_an_oversized_download_is_cut_off(self, fm, manifest_path, tmp_path):
        files = dict(FILES, **{"config.json": FILES["config.json"] * 1000})
        with pytest.raises(fm.FetchError, match="config.json"):
            fm.fetch(fm.load_manifest(manifest_path), tmp_path / "out",
                     session=FakeSession(_file_routes(files)))
        assert not (tmp_path / "out").exists()

    def test_an_http_error_is_refused(self, fm, manifest_path, tmp_path):
        routes = _file_routes()
        del routes[_resolve_url("tokenizer.json")]
        with pytest.raises(fm.FetchError, match="tokenizer.json"):
            fm.fetch(fm.load_manifest(manifest_path), tmp_path / "out", session=FakeSession(routes))
        assert not (tmp_path / "out").exists()

    def test_a_redirect_off_https_is_refused(self, fm, manifest_path, tmp_path):
        routes = _file_routes()
        url = _resolve_url("config.json")
        routes[url] = FakeResponse(url, FILES["config.json"], final_url="http://cdn.example/config.json")
        with pytest.raises(fm.FetchError, match="https"):
            fm.fetch(fm.load_manifest(manifest_path), tmp_path / "out", session=FakeSession(routes))

    def test_an_existing_destination_is_not_touched(self, fm, manifest_path, tmp_path):
        dest = tmp_path / "out"
        dest.mkdir()
        (dest / "keep").write_text("mine")
        session = FakeSession(_file_routes())
        with pytest.raises(fm.FetchError, match="exists"):
            fm.fetch(fm.load_manifest(manifest_path), dest, session=session)
        assert session.requests == []
        assert (dest / "keep").read_text() == "mine"

    def test_main_reports_failure_with_exit_1(self, fm, manifest_path, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(fm, "_new_session", lambda: FakeSession({}))
        code = fm.main(["--dest", str(tmp_path / "out"), "--manifest", str(manifest_path)])
        assert code == 1
        assert "config.json" in capsys.readouterr().err

    def test_main_succeeds_with_exit_0(self, fm, manifest_path, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(fm, "_new_session", lambda: FakeSession(_file_routes()))
        code = fm.main(["--dest", str(tmp_path / "out"), "--manifest", str(manifest_path)])
        assert code == 0
        out = capsys.readouterr().out
        assert str(sum(len(b) for b in FILES.values())) in out

    def test_the_real_session_sends_no_netrc_credentials(self, fm):
        session = fm._new_session()
        try:
            # requests applies ~/.netrc only when no auth is set on the session.
            assert session.auth is not None
            import requests

            prepared = session.prepare_request(requests.Request("GET", "https://huggingface.co/x"))
            assert "Authorization" not in prepared.headers
        finally:
            session.close()


# ---------------------------------------------------------------------------
# --generate-manifest (maintainer step)
# ---------------------------------------------------------------------------


def _tree(files: dict[str, bytes], extra: dict[str, bytes] | None = None, lfs: dict | None = None):
    entries = []
    for name, data in {**files, **(extra or {})}.items():
        entry = {"type": "file", "path": name, "size": len(data)}
        if lfs and name in lfs:
            entry["lfs"] = {"oid": lfs[name], "size": len(data)}
        entries.append(entry)
    entries.append({"type": "directory", "path": "onnx"})
    return json.dumps(entries).encode()


TREE_URL = (
    "https://huggingface.co/api/models/Qdrant/all-MiniLM-L6-v2-onnx/tree/"
    f"{REVISION}?recursive=true"
)


class TestGenerateManifest:
    def test_writes_the_manifest_fetch_and_verify_use(self, fm, tmp_path, model_dir):
        routes = _file_routes()
        routes[_resolve_url("README.md")] = b"readme"
        routes[TREE_URL] = _tree(
            FILES, extra={"README.md": b"readme", "vocab.txt": b"v"},
            lfs={"model.onnx": hashlib.sha256(FILES["model.onnx"]).hexdigest()},
        )
        out = tmp_path / "generated.json"
        fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION, out,
                             session=FakeSession(routes))
        manifest = fm.load_manifest(out)
        assert manifest == _manifest_for(FILES)  # README.md and vocab.txt left out
        assert fm.verify_dir(model_dir, manifest) == []

    def test_an_lfs_digest_mismatch_is_refused(self, fm, tmp_path):
        routes = _file_routes()
        routes[TREE_URL] = _tree(FILES, lfs={"model.onnx": "0" * 64})
        with pytest.raises(fm.FetchError, match="model.onnx"):
            fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION,
                                 tmp_path / "m.json", session=FakeSession(routes))
        assert not (tmp_path / "m.json").exists()

    def test_a_required_file_absent_from_the_repo_is_refused(self, fm, tmp_path):
        files = {k: v for k, v in FILES.items() if k != "special_tokens_map.json"}
        routes = _file_routes(files)
        routes[TREE_URL] = _tree(files)
        with pytest.raises(fm.FetchError, match="special_tokens_map.json"):
            fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", REVISION,
                                 tmp_path / "m.json", session=FakeSession(routes))

    def test_a_branch_name_is_refused(self, fm, tmp_path):
        with pytest.raises(fm.ManifestError, match="40"):
            fm.generate_manifest("sentence-transformers/all-MiniLM-L6-v2", "main",
                                 tmp_path / "m.json", session=FakeSession({}))


# ---------------------------------------------------------------------------
# Fetched model -> server, end to end (tiny model, no network)
# ---------------------------------------------------------------------------


def test_a_fetched_tiny_model_verifies_and_serves(tmp_path, monkeypatch, no_network):
    from test_offline_model import TINY_DIM, write_tiny_model

    fm = _load("fetch_model.py")
    source = write_tiny_model(tmp_path / "source")
    files = {p.name: p.read_bytes() for p in source.iterdir()}
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(_manifest_for(files)))
    dest = tmp_path / "fetched"
    fm.fetch(fm.load_manifest(manifest_path), dest, session=FakeSession(_file_routes(files)))
    assert fm.main(["--verify", str(dest), "--manifest", str(manifest_path)]) == 0

    for var in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
        monkeypatch.delenv(var, raising=False)
    from huggingface_hub import constants

    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", constants.HF_HUB_OFFLINE)
    monkeypatch.setattr(constants, "HF_HUB_DISABLE_TELEMETRY", constants.HF_HUB_DISABLE_TELEMETRY)
    monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(dest))
    server = _load("server.py")
    assert len(server.embed("hello world")) == TINY_DIM
    # Loading wrote nothing, so the directory still verifies.
    assert fm.main(["--verify", str(dest), "--manifest", str(manifest_path)]) == 0
    assert no_network == []
