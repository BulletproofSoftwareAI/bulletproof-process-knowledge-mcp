"""No symbolic link anywhere in QDRANT_API_KEY_FILE's path.

O_NOFOLLOW protects only the last component, so a path through a symbolically
linked directory used to be followed. Every component must be refused when it
is a symbolic link, and the refusal names that component (its path, never the
content).

The cases are bulletproof-memory's, in tests/fixtures/secret-file-paths.json:
a verbatim copy of packages/mcp-server/tests/fixtures/secret-file-paths.json
there (commit c7c310a), which its Node and Python readers both run. The copy
is pinned by SHA-256 below; with PK_TEST_MEMORY_REPO naming a bulletproof-memory
checkout, a further test asserts the two files are identical, so the readers of
both repositories accept and refuse the same paths.

Run with:  python -m pytest
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "secret-file-paths.json"
FIXTURE_SHA256 = "e53b1320da55c155cfddb0d8e97971594ce68c2b3026a1602d20ad9b9ac0e25e"
MEMORY_FIXTURE = Path("packages", "mcp-server", "tests", "fixtures", "secret-file-paths.json")
MODULES = ["server.py", "ingest.py"]
VALUE = "3f9a1c0e8b7d6a5f4e3d2c1b0a998877"
VAR = "QDRANT_API_KEY_FILE"

_CASES = json.loads(FIXTURE.read_text())["cases"]
_IS_ROOT = hasattr(os, "getuid") and os.getuid() == 0
_counter = 0


def _load(filename: str):
    global _counter
    _counter += 1
    name = f"_pk_paths_{Path(filename).stem}_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("QDRANT_API_KEY", VAR):
        monkeypatch.delenv(var, raising=False)


def _build(base: str, case: dict, restore: list) -> str:
    root = os.path.join(base, "root")
    os.mkdir(root, 0o700)
    for step in case["make"]:
        op, p = step[0], os.path.join(root, step[1])
        if op == "dir":
            os.mkdir(p, 0o700)
        elif op == "file":
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, (VALUE + "\n").encode())
            finally:
                os.close(fd)
        elif op == "link":
            os.symlink(step[2], p)
        elif op == "chmod":
            os.chmod(p, int(step[2], 8))
            restore.append(p)
        else:
            raise AssertionError("unknown make step " + op)
    return root


@pytest.fixture
def base(tmp_path):
    # The root's own path must hold no symbolic link (macOS: /var -> /private/var).
    restore: list = []
    yield os.path.realpath(tmp_path), restore
    for p in restore:
        os.chmod(p, 0o700)


def test_the_case_table_is_the_pinned_copy():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


@pytest.mark.skipif(not os.environ.get("PK_TEST_MEMORY_REPO"),
                    reason="PK_TEST_MEMORY_REPO names no bulletproof-memory checkout")
def test_the_case_table_matches_bulletproof_memory():
    theirs = Path(os.environ["PK_TEST_MEMORY_REPO"]) / MEMORY_FIXTURE
    assert theirs.read_bytes() == FIXTURE.read_bytes()


@pytest.mark.parametrize("filename", MODULES)
@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_secret_file_paths(base, monkeypatch, case, filename):
    if case.get("skip_if_root") and _IS_ROOT:
        pytest.skip("relies on a permission root ignores")
    where, restore = base
    root = _build(where, case, restore)
    path = root + "/" + case["path"]  # as written: no normalisation of '..' or '//'
    if "cwd" in case:
        monkeypatch.chdir(os.path.join(root, case["cwd"]))
        path = case["path"]
    monkeypatch.setenv(VAR, path)
    module = _load(filename)
    if case["expect"] == "accept":
        assert module.read_secret("QDRANT_API_KEY") == VALUE
        return
    with pytest.raises(module.ConfigError) as info:
        module.read_secret("QDRANT_API_KEY")
    msg = str(info.value)
    assert VAR in msg
    assert VALUE not in msg
    if case["expect"] == "symlink":
        assert os.path.join(root, case["component"]) + " is a symbolic link" in msg
    elif case["expect"] == "dotdot":
        assert "'..'" in msg
    elif case["expect"] == "errno":
        assert "cannot be opened (" + case["errno"] + ")" in msg
    else:
        assert "not a regular file" in msg


@pytest.mark.parametrize("filename", MODULES)
@pytest.mark.skipif(not os.path.islink("/tmp"), reason="/tmp is not a symbolic link here (macOS only)")
def test_platform_tmp_link_is_refused_and_the_real_path_read(monkeypatch, filename):
    real = tempfile.mkdtemp(prefix="pk-platform-", dir=os.path.realpath("/tmp"))
    secret = os.path.join(real, "secret")
    try:
        fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, (VALUE + "\n").encode())
        os.close(fd)
        monkeypatch.setenv(VAR, "/tmp/" + os.path.basename(real) + "/secret")
        module = _load(filename)
        with pytest.raises(module.ConfigError, match=rf"{VAR}: /tmp is a symbolic link"):
            module.read_secret("QDRANT_API_KEY")
        monkeypatch.setenv(VAR, secret)
        assert _load(filename).read_secret("QDRANT_API_KEY") == VALUE
    finally:
        os.unlink(secret)
        os.rmdir(real)


@pytest.mark.parametrize("filename", MODULES)
class TestOpensAndPlatform:
    def _file(self, tmp_path) -> str:
        path = os.path.join(os.path.realpath(tmp_path), "k")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, VALUE.encode())
        os.close(fd)
        return path

    def test_every_directory_is_opened_no_follow_relative_to_its_parent(
        self, filename, tmp_path, monkeypatch
    ):
        path = self._file(tmp_path)
        monkeypatch.setenv(VAR, path)
        module = _load(filename)
        calls: list[tuple[str, int, object]] = []
        real_open = os.open

        def recording_open(name, flags, *args, **kwargs):
            calls.append((name, flags, kwargs.get("dir_fd")))
            return real_open(name, flags, *args, **kwargs)

        monkeypatch.setattr(module.os, "open", recording_open)
        # The wrapper stands in for os.open, so it must count as dir_fd-capable.
        monkeypatch.setattr(module.os, "supports_dir_fd", os.supports_dir_fd | {recording_open})
        assert module.read_secret("QDRANT_API_KEY") == VALUE
        parts = [c for c in path.split("/") if c]
        assert [name for name, _, _ in calls] == ["/", *parts]
        assert calls[0][1] & os.O_DIRECTORY
        for name, flags, dir_fd in calls[1:-1]:
            assert flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW and dir_fd is not None, name
        leaf_flags, leaf_dir_fd = calls[-1][1], calls[-1][2]
        assert leaf_flags & os.O_NOFOLLOW and leaf_flags & os.O_NONBLOCK
        assert not leaf_flags & os.O_DIRECTORY
        assert leaf_dir_fd is not None

    @pytest.mark.parametrize("flag", ["O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY"])
    def test_a_platform_without_the_flag_is_refused(self, filename, tmp_path, monkeypatch, flag):
        monkeypatch.setenv(VAR, self._file(tmp_path))
        module = _load(filename)
        monkeypatch.delattr(module.os, flag)
        with pytest.raises(module.ConfigError, match=flag) as exc:
            module.read_secret("QDRANT_API_KEY")
        assert VALUE not in str(exc.value)

    def test_a_platform_without_dir_fd_is_refused(self, filename, tmp_path, monkeypatch):
        monkeypatch.setenv(VAR, self._file(tmp_path))
        module = _load(filename)
        monkeypatch.setattr(module.os, "supports_dir_fd", set())
        with pytest.raises(module.ConfigError, match="relative to a directory"):
            module.read_secret("QDRANT_API_KEY")

    def test_a_bad_file_at_import_is_held_not_raised(self, filename, tmp_path, monkeypatch):
        real = os.path.realpath(tmp_path)
        os.mkdir(os.path.join(real, "real"), 0o700)
        os.symlink("real", os.path.join(real, "link"))
        fd = os.open(os.path.join(real, "real", "k"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, VALUE.encode())
        os.close(fd)
        monkeypatch.setenv(VAR, os.path.join(real, "link", "k"))
        module = _load(filename)
        error = module.Config.QDRANT_API_KEY_ERROR if filename == "server.py" else module.QDRANT_API_KEY_ERROR
        assert error is not None
        assert os.path.join(real, "link") + " is a symbolic link" in str(error)
        assert VALUE not in str(error)
