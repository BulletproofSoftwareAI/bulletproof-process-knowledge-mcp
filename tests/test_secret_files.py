"""Credentials from files: QDRANT_API_KEY_FILE.

QDRANT_API_KEY is the only credential server.py and ingest.py read. With
QDRANT_API_KEY_FILE set, the key is read from that file instead, under the
rules these tests pin. Every failure must name the variable and must never
contain the secret.

Run with:  python -m pytest
"""

from __future__ import annotations

import importlib.util
import inspect
import logging
import os
import secrets
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULES = ["server.py", "ingest.py"]

_counter = 0


def _load(filename: str):
    """Import a fresh copy of server.py or ingest.py, reading the current env."""
    global _counter
    _counter += 1
    name = f"_pk_secret_{Path(filename).stem}_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("QDRANT_API_KEY", "QDRANT_API_KEY_FILE", "EMBEDDING_MODEL_DIR", "AUDIT_BUS_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def secret() -> str:
    return "pk-" + secrets.token_hex(16)


def _secret_file(path: Path, content: str | bytes, mode: int = 0o600) -> Path:
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    os.chmod(path, mode)
    return path


@pytest.mark.parametrize("filename", MODULES)
class TestReadSecret:
    def _read(self, filename):
        return _load(filename).read_secret("QDRANT_API_KEY")

    def _error(self, filename, secret) -> str:
        module = _load(filename)
        with pytest.raises(module.ConfigError) as exc:
            module.read_secret("QDRANT_API_KEY")
        message = str(exc.value)
        assert "QDRANT_API_KEY" in message
        assert secret not in message
        return message

    # -- unchanged behaviour ------------------------------------------------

    def test_neither_set_is_none(self, filename):
        assert self._read(filename) is None

    def test_the_variable_alone_is_used_as_before(self, filename, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY", secret)
        assert self._read(filename) == secret

    def test_an_empty_file_variable_counts_as_unset(self, filename, monkeypatch, secret):
        # Same rule as QDRANT_API_KEY itself, where "" has always meant "no key".
        monkeypatch.setenv("QDRANT_API_KEY", secret)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", "")
        assert self._read(filename) == secret

    # -- reading the file ---------------------------------------------------

    def test_value_comes_from_the_file(self, filename, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret)))
        assert self._read(filename) == secret

    @pytest.mark.parametrize("ending", ["\n", "\r\n"])
    def test_one_trailing_newline_is_stripped(self, filename, tmp_path, monkeypatch, secret, ending):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret + ending)))
        assert self._read(filename) == secret

    @pytest.mark.parametrize("mode", [0o400, 0o600, 0o440, 0o640])
    def test_owner_and_group_read_are_allowed(self, filename, tmp_path, monkeypatch, secret, mode):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret, mode)))
        assert self._read(filename) == secret

    def test_a_file_at_the_size_bound_is_accepted(self, filename, tmp_path, monkeypatch):
        module = _load(filename)
        value = "k" * module.MAX_SECRET_FILE_BYTES
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", value)))
        assert module.read_secret("QDRANT_API_KEY") == value

    def test_the_file_is_opened_once_with_nofollow_and_nonblock(
        self, filename, tmp_path, monkeypatch, secret
    ):
        module = _load(filename)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret)))
        calls: list[int] = []
        real_open = os.open

        def counting_open(path, flags, *args, **kwargs):
            calls.append(flags)
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(module.os, "open", counting_open)
        # The wrapper stands in for os.open, so it must count as dir_fd-capable.
        monkeypatch.setattr(module.os, "supports_dir_fd", os.supports_dir_fd | {counting_open})
        assert module.read_secret("QDRANT_API_KEY") == secret
        # Every directory on the path is opened with O_DIRECTORY (see
        # test_secret_file_paths.py); the file itself exactly once.
        leaf = [flags for flags in calls if not flags & os.O_DIRECTORY]
        assert len(leaf) == 1
        assert leaf[0] & os.O_NOFOLLOW
        assert leaf[0] & os.O_NONBLOCK

    # -- refusals -----------------------------------------------------------

    def test_both_set_is_an_error(self, filename, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY", secret)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret)))
        message = self._error(filename, secret)
        assert "QDRANT_API_KEY_FILE" in message

    def test_a_missing_file(self, filename, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(tmp_path / "absent"))
        assert "QDRANT_API_KEY_FILE" in self._error(filename, secret)

    def test_a_symlink_is_not_followed(self, filename, tmp_path, monkeypatch, secret):
        target = _secret_file(tmp_path / "real", secret)
        (tmp_path / "link").symlink_to(target)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(tmp_path / "link"))
        assert "symbolic link" in self._error(filename, secret)

    def test_a_directory_is_refused(self, filename, tmp_path, monkeypatch, secret):
        (tmp_path / "d").mkdir()
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(tmp_path / "d"))
        self._error(filename, secret)

    def test_a_fifo_is_refused_without_blocking(self, filename, tmp_path, monkeypatch, secret):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo, 0o600)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(fifo))
        module = _load(filename)
        outcome: list[BaseException | str] = []

        def attempt():
            try:
                outcome.append(module.read_secret("QDRANT_API_KEY"))
            except BaseException as exc:  # noqa: BLE001 - reported below
                outcome.append(exc)

        worker = threading.Thread(target=attempt, daemon=True)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive(), "opening a FIFO blocked: O_NONBLOCK missing"
        assert isinstance(outcome[0], module.ConfigError)
        assert "regular file" in str(outcome[0])

    @pytest.mark.parametrize("mode", [0o604, 0o601, 0o602, 0o644, 0o660, 0o620, 0o666])
    def test_other_access_and_group_write_are_refused(
        self, filename, tmp_path, monkeypatch, secret, mode
    ):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret, mode)))
        assert oct(mode)[2:] in self._error(filename, secret)

    def test_a_file_over_the_size_bound_is_refused(self, filename, tmp_path, monkeypatch, secret):
        module = _load(filename)
        value = secret + "k" * module.MAX_SECRET_FILE_BYTES
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", value)))
        assert "bytes" in self._error(filename, secret)

    @pytest.mark.parametrize("content", ["", "\n", "\r\n"])
    def test_an_empty_value_is_refused(self, filename, tmp_path, monkeypatch, secret, content):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", content)))
        assert "empty" in self._error(filename, secret)

    @pytest.mark.parametrize(
        "template",
        ["{s}\n\n", "{s}\nsecond-line", "{s}\tx", " {s}", "{s} ", "{s}\x00"],
        ids=["two-newlines", "two-lines", "tab", "leading-space", "trailing-space", "nul"],
    )
    def test_a_value_unusable_as_a_header_is_refused(
        self, filename, tmp_path, monkeypatch, secret, template
    ):
        # requests rejects such a header with an error that quotes the value,
        # which would put the key in the log; refuse it here instead.
        content = template.format(s=secret)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", content)))
        self._error(filename, secret)

    @pytest.mark.parametrize(
        "template",
        ["﻿{s}", "{s}é", "{s} x", "{s} x", "{s}​"],
        ids=["utf8-bom", "e-acute", "nbsp", "line-separator", "zero-width-space"],
    )
    def test_a_value_that_is_not_printable_ascii_is_refused(
        self, filename, tmp_path, monkeypatch, secret, template
    ):
        # A BOM or other non-ASCII character used to pass the checks and then
        # fail, or be sent mangled, inside the HTTP client.
        content = template.format(s=secret)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", content)))
        assert "printable ASCII" in self._error(filename, secret)

    def test_printable_ascii_punctuation_is_accepted(self, filename, tmp_path, monkeypatch, secret):
        value = secret + "-_.~+/=!#$%&*^|:;,?@[]{}()<>'\"`\\"
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", value + "\n")))
        assert self._read(filename) == value

    def test_non_utf8_is_refused(self, filename, tmp_path, monkeypatch, secret):
        monkeypatch.setenv(
            "QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret.encode() + b"\xff"))
        )
        assert "UTF-8" in self._error(filename, secret)

    def test_a_platform_without_o_nofollow_is_refused(
        self, filename, tmp_path, monkeypatch, secret
    ):
        module = _load(filename)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret)))
        monkeypatch.delattr(module.os, "O_NOFOLLOW")
        with pytest.raises(module.ConfigError, match="O_NOFOLLOW") as exc:
            module.read_secret("QDRANT_API_KEY")
        assert secret not in str(exc.value)


class TestKeyReachesQdrantRequests:
    def test_server_sends_the_key_from_the_file(self, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret + "\n")))
        server = _load("server.py")
        assert server.Config.QDRANT_API_KEY == secret
        assert server._q_headers()["api-key"] == secret

    def test_ingest_sends_the_key_from_the_file(self, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret + "\n")))
        ingest = _load("ingest.py")
        assert ingest.QDRANT_API_KEY == secret
        assert ingest.headers()["api-key"] == secret


class TestBadSecretStopsTheProcess:
    """A bad QDRANT_API_KEY_FILE must not leave the process running without a
    key: the server exits at start and ingest returns 2, and a request that is
    attempted anyway fails instead of going out unauthenticated."""

    @pytest.fixture
    def bad_file(self, tmp_path, monkeypatch, secret):
        path = _secret_file(tmp_path / "k", secret, 0o644)  # world-readable
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(path))
        return path

    def test_importing_does_not_raise(self, bad_file):
        _load("server.py")
        _load("ingest.py")

    def test_server_exits_2_at_start(self, bad_file, monkeypatch, caplog, secret):
        server = _load("server.py")
        reached: list[bool] = []

        async def fake_stdio():
            reached.append(True)

        monkeypatch.setattr(server, "run_stdio", fake_stdio)
        monkeypatch.setattr(sys, "argv", ["server.py"])
        with pytest.raises(SystemExit) as exc:
            server.main()
        assert exc.value.code == 2
        assert reached == []
        assert "QDRANT_API_KEY_FILE" in caplog.text
        assert secret not in caplog.text

    def test_server_requests_fail_rather_than_go_out_without_the_key(
        self, bad_file, monkeypatch, caplog, secret
    ):
        server = _load("server.py")
        sent: list[dict] = []
        monkeypatch.setattr(server, "embed", lambda text: [0.0])
        monkeypatch.setattr(server.requests, "post", lambda *a, **k: sent.append(k))
        with pytest.raises(server.ConfigError):
            server._q_headers()
        with caplog.at_level(logging.ERROR, logger="process-knowledge-mcp"):
            out = server.tool_process_query({"query": "anything"})
        assert out == {"error": "backend_unavailable"}
        assert sent == []
        assert "QDRANT_API_KEY_FILE" in caplog.text
        assert secret not in caplog.text

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_ingest_returns_2_before_any_work(self, bad_file, monkeypatch, capsys, secret, dry_run):
        ingest = _load("ingest.py")

        class NoHTTP:
            def __getattr__(self, name):
                raise AssertionError(f"ingest called requests.{name} with a bad key file")

        monkeypatch.setattr(ingest, "requests", NoHTTP())
        argv = ["--knowledge-root", str(REPO_ROOT / "examples" / "knowledge")]
        assert ingest.main(argv + (["--dry-run"] if dry_run else [])) == 2
        err = capsys.readouterr().err
        assert "QDRANT_API_KEY_FILE" in err
        assert secret not in err

    @pytest.mark.parametrize(
        "content, mode, expected",
        [
            (lambda s: s, 0o644, "other users"),
            (lambda s: " " + s, 0o600, "spaces"),
            (lambda s: s + "\x07", 0o600, "printable"),
            (lambda s: s + "\n" + s, 0o600, "printable"),
        ],
    )
    def test_ingest_prints_the_error_but_never_the_key(
        self, tmp_path, monkeypatch, capsys, secret, content, mode, expected
    ):
        # The printed configuration error comes from the exception alone: the
        # key read from the file, whatever is wrong with it, is never printed.
        path = _secret_file(tmp_path / "k", content(secret), mode)
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(path))
        ingest = _load("ingest.py")
        assert ingest.QDRANT_API_KEY is None
        assert isinstance(ingest.QDRANT_API_KEY_ERROR, ingest.ConfigError)
        argv = ["--knowledge-root", str(REPO_ROOT / "examples" / "knowledge"), "--dry-run"]
        assert ingest.main(argv) == 2
        err = capsys.readouterr().err
        assert err.startswith("configuration error: QDRANT_API_KEY_FILE: ")
        assert expected in err
        assert secret not in err

    def test_ingest_good_key_has_no_error(self, tmp_path, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY_FILE", str(_secret_file(tmp_path / "k", secret)))
        ingest = _load("ingest.py")
        assert ingest.QDRANT_API_KEY == secret
        assert ingest.QDRANT_API_KEY_ERROR is None

    def test_ingest_headers_raise(self, bad_file):
        ingest = _load("ingest.py")
        with pytest.raises(ingest.ConfigError):
            ingest.headers()


class TestSharedCodeIsIdentical:
    @pytest.mark.parametrize(
        "name",
        ["read_secret", "_secret_path_components", "_open_secret_no_follow",
         "_is_symlink_at"],
    )
    def test_same_source_in_server_and_ingest(self, name):
        server = _load("server.py")
        ingest = _load("ingest.py")
        assert inspect.getsource(getattr(server, name)) == inspect.getsource(getattr(ingest, name))

    def test_same_size_bound(self):
        assert _load("server.py").MAX_SECRET_FILE_BYTES == _load("ingest.py").MAX_SECRET_FILE_BYTES
