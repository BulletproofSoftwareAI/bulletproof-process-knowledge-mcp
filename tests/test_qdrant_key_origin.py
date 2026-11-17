"""Where the Qdrant API key may be sent.

The key read from QDRANT_API_KEY_FILE is bound to the hosts in
QDRANT_API_KEY_ALLOWED_HOSTS (default: localhost, 127.0.0.1, ::1 and the
stack's service name, qdrant). Setting QDRANT_API_KEY_ALLOWED_HOSTS binds a
key from plain QDRANT_API_KEY too. A request carrying the key, bound or not,
never follows a redirect, and a bound key over plain http never goes through
an environment proxy. With no key, nothing changes.

Several tests stand up real HTTP listeners on 127.0.0.1: one plays the
Qdrant the key belongs to, another the wrong host, redirect target or proxy
the key must never reach.

Run with:  python -m pytest
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import os
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULES = ["server.py", "ingest.py"]
SETTING = "QDRANT_API_KEY_ALLOWED_HOSTS"

_counter = 0


def _load(filename: str):
    """Import a fresh copy of server.py or ingest.py, reading the current env."""
    global _counter
    _counter += 1
    name = f"_pk_origin_{Path(filename).stem}_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "QDRANT_URL", "QDRANT_API_KEY", "QDRANT_API_KEY_FILE", SETTING,
        "EMBEDDING_MODEL_DIR", "AUDIT_BUS_URL",
        "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
        "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def secret() -> str:
    return "pk-" + secrets.token_hex(16)


@pytest.fixture
def key_file(tmp_path, secret, monkeypatch) -> Path:
    path = tmp_path / "qdrant-key"
    path.write_text(secret + "\n")
    os.chmod(path, 0o600)
    monkeypatch.setenv("QDRANT_API_KEY_FILE", str(path))
    return path


# ---------------------------------------------------------------------------
# Real HTTP listeners
# ---------------------------------------------------------------------------
class Listener:
    """An HTTP server on 127.0.0.1 that records every request it receives.

    respond(handler) decides the answer; by default a 200 that satisfies
    q_search (a JSON "result" list) and collection_exists (any 200).
    """

    def __init__(self):
        self.requests: list[dict] = []
        self.redirect_to: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                outer.requests.append(
                    {"method": self.command, "path": self.path,
                     "headers": {k.lower(): v for k, v in self.headers.items()}}
                )
                if outer.redirect_to is not None:
                    self.send_response(307)
                    self.send_header("Location", outer.redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps({"result": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def keys_received(self) -> list[str]:
        return [r["headers"]["api-key"] for r in self.requests if "api-key" in r["headers"]]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def qdrant():
    lst = Listener()
    yield lst
    lst.close()


@pytest.fixture
def elsewhere():
    """The wrong host, redirect target or proxy."""
    lst = Listener()
    yield lst
    lst.close()


def _keyed_call(filename: str, monkeypatch):
    """Load the module and return a callable that makes one Qdrant request."""
    module = _load(filename)
    if filename == "server.py":
        monkeypatch.setattr(module, "embed", lambda text: [0.0])
        return module, lambda: module.q_search("anything")
    return module, module.collection_exists


# ---------------------------------------------------------------------------
# The allowed path
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
class TestAllowedPath:
    def test_file_key_reaches_loopback_qdrant(self, filename, key_file, secret, qdrant, monkeypatch):
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert qdrant.keys_received() == [secret]

    def test_file_key_reaches_a_listed_host(self, filename, key_file, secret, qdrant, monkeypatch):
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        monkeypatch.setenv(SETTING, "qdrant.internal, 127.0.0.1")
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert qdrant.keys_received() == [secret]

    def test_no_key_no_header(self, filename, qdrant, monkeypatch):
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert len(qdrant.requests) == 1
        assert qdrant.keys_received() == []


# ---------------------------------------------------------------------------
# The wrong host
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
class TestWrongHost:
    def test_file_key_never_reaches_an_unlisted_host(
        self, filename, key_file, secret, elsewhere, monkeypatch
    ):
        # The listener at 127.0.0.1 plays the wrong host: only "localhost" is listed.
        monkeypatch.setenv("QDRANT_URL", elsewhere.url)
        monkeypatch.setenv(SETTING, "localhost")
        module, call = _keyed_call(filename, monkeypatch)
        with pytest.raises(module.ConfigError) as exc:
            call()
        assert elsewhere.requests == []
        assert SETTING in str(exc.value)
        assert secret not in str(exc.value)

    def test_env_key_is_bound_once_the_setting_is_set(
        self, filename, secret, elsewhere, monkeypatch
    ):
        monkeypatch.setenv("QDRANT_API_KEY", secret)
        monkeypatch.setenv("QDRANT_URL", elsewhere.url)
        monkeypatch.setenv(SETTING, "qdrant")
        module, call = _keyed_call(filename, monkeypatch)
        with pytest.raises(module.ConfigError):
            call()
        assert elsewhere.requests == []

    def test_file_key_default_list_refuses_another_host(
        self, filename, key_file, secret, monkeypatch
    ):
        monkeypatch.setenv("QDRANT_URL", "http://qdrant.example:6333")
        module, call = _keyed_call(filename, monkeypatch)
        sent: list = []

        class Recorder:
            def __getattr__(self, name):
                def record(*a, **k):
                    sent.append((name, a, k))
                    raise AssertionError("a request was made")
                return record

        monkeypatch.setattr(module, "requests", Recorder())
        with pytest.raises(module.ConfigError) as exc:
            call()
        assert sent == []
        assert secret not in str(exc.value)


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
class TestRedirects:
    @pytest.mark.parametrize("source", ["file", "env"])
    def test_keyed_request_never_follows_a_redirect(
        self, filename, source, tmp_path, secret, qdrant, elsewhere, monkeypatch
    ):
        if source == "file":
            path = tmp_path / "k"
            path.write_text(secret)
            os.chmod(path, 0o600)
            monkeypatch.setenv("QDRANT_API_KEY_FILE", str(path))
        else:
            monkeypatch.setenv("QDRANT_API_KEY", secret)
        qdrant.redirect_to = elsewhere.url
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        module, call = _keyed_call(filename, monkeypatch)
        with pytest.raises(Exception) as exc:
            call()
        assert elsewhere.requests == []
        assert qdrant.keys_received() == [secret]
        assert type(exc.value).__name__ == "QdrantRedirectRefused"
        assert "307" in str(exc.value)
        assert secret not in str(exc.value)
        assert elsewhere.url not in str(exc.value)

    def test_without_a_key_redirects_are_followed_as_before(
        self, filename, qdrant, elsewhere, monkeypatch
    ):
        qdrant.redirect_to = elsewhere.url
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert len(elsewhere.requests) == 1
        assert elsewhere.keys_received() == []


def test_server_tool_reports_backend_unavailable_on_a_redirect(
    tmp_path, secret, qdrant, elsewhere, monkeypatch, caplog
):
    monkeypatch.setenv("QDRANT_API_KEY", secret)
    qdrant.redirect_to = elsewhere.url
    monkeypatch.setenv("QDRANT_URL", qdrant.url)
    server = _load("server.py")
    monkeypatch.setattr(server, "embed", lambda text: [0.0])
    with caplog.at_level(logging.ERROR, logger="process-knowledge-mcp"):
        out = server.tool_process_query({"query": "anything"})
        lookup = server.tool_process_lookup({"id": "X-1", "domain": "a.b"})
    assert out == {"error": "backend_unavailable"}
    assert lookup == {"error": "backend_unavailable"}
    assert elsewhere.requests == []
    assert "QdrantRedirectRefused" in caplog.text
    assert secret not in caplog.text


# ---------------------------------------------------------------------------
# Proxies
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
class TestProxies:
    def test_bound_key_over_http_skips_environment_proxies(
        self, filename, key_file, secret, qdrant, elsewhere, monkeypatch
    ):
        for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(var, elsewhere.url)
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert elsewhere.requests == []
        assert qdrant.keys_received() == [secret]

    def test_bound_key_skips_a_host_specific_proxy_variable(
        self, filename, key_file, secret, qdrant, elsewhere, monkeypatch
    ):
        # urllib turns any <name>_proxy variable into a proxy for <name>, and
        # requests looks up "http://<host>" before "http": overriding only the
        # scheme keys would leave this one in place.
        monkeypatch.setenv("http://127.0.0.1_proxy", elsewhere.url)
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert elsewhere.requests == []
        assert qdrant.keys_received() == [secret]

    def test_no_key_still_uses_environment_proxies(self, filename, qdrant, elsewhere, monkeypatch):
        monkeypatch.setenv("HTTP_PROXY", elsewhere.url)
        monkeypatch.setenv("http_proxy", elsewhere.url)
        monkeypatch.setenv("QDRANT_URL", qdrant.url)
        _, call = _keyed_call(filename, monkeypatch)
        call()
        assert len(elsewhere.requests) == 1
        assert qdrant.requests == []


# ---------------------------------------------------------------------------
# The unbound env key keeps its old behaviour (apart from redirects)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
def test_env_key_without_the_setting_is_not_host_checked(filename, secret, monkeypatch):
    monkeypatch.setenv("QDRANT_API_KEY", secret)
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.example:6333")
    module, call = _keyed_call(filename, monkeypatch)
    calls: list = []

    class Ok:
        status_code = 200

        def json(self):
            return {"result": []}

        def raise_for_status(self):
            pass

    class Recorder:
        def __getattr__(self, name):
            def record(url, **k):
                calls.append((name, url, k))
                return Ok()
            return record

    monkeypatch.setattr(module, "requests", Recorder())
    call()
    assert len(calls) == 1
    name, url, kwargs = calls[0]
    assert url.startswith("http://qdrant.example:6333/collections/process_knowledge")
    assert kwargs["headers"]["api-key"] == secret
    assert kwargs["allow_redirects"] is False
    assert "proxies" not in kwargs
    if filename == "server.py":
        assert _load("server.py").startup_check() is None


# ---------------------------------------------------------------------------
# Start-up refuses an endpoint the key may not go to
# ---------------------------------------------------------------------------
class TestStartup:
    def test_server_exits_2(self, key_file, secret, monkeypatch, caplog):
        monkeypatch.setenv("QDRANT_URL", "http://qdrant.example:6333")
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
        assert SETTING in caplog.text
        assert secret not in caplog.text

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_ingest_returns_2_before_any_request(self, key_file, secret, monkeypatch, capsys, dry_run):
        monkeypatch.setenv("QDRANT_URL", "http://qdrant.example:6333")
        ingest = _load("ingest.py")

        class NoHTTP:
            def __getattr__(self, name):
                raise AssertionError(f"ingest called requests.{name}")

        monkeypatch.setattr(ingest, "requests", NoHTTP())
        argv = ["--knowledge-root", str(REPO_ROOT / "examples" / "knowledge")]
        assert ingest.main(argv + (["--dry-run"] if dry_run else [])) == 2
        err = capsys.readouterr().err
        assert SETTING in err
        assert secret not in err

    @pytest.mark.parametrize(
        "url",
        ["http://qdrant:6333", "http://localhost:6333", "http://127.0.0.1:6333",
         "http://[::1]:6333", "https://QDRANT:6333/", "http://LocalHost:6333"],
    )
    def test_default_hosts_pass(self, key_file, monkeypatch, url):
        monkeypatch.setenv("QDRANT_URL", url)
        server = _load("server.py")
        server.startup_check()
        ingest = _load("ingest.py")
        ingest.check_qdrant_url(ingest.QDRANT_URL, ingest.QDRANT_API_KEY_HOSTS)


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("filename", MODULES)
class TestCheckQdrantUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "ftp://127.0.0.1/",
            "file:///etc/passwd",
            "127.0.0.1:6333",
            "http://127.0.0.1:6333#frag",
            "http://qdrant.example#@127.0.0.1:6333",
            "http://127.0.0.1\\@qdrant.example:6333",
            "http://127.0.0.1:6333 /x",
            "http://qdrant.example:6333",
            "http://127.0.0.1.qdrant.example:6333",
            "http://qdrant./",
            "http://",
        ],
    )
    def test_refused(self, filename, url):
        module = _load(filename)
        with pytest.raises(module.ConfigError):
            module.check_qdrant_url(url, module.DEFAULT_QDRANT_ALLOWED_HOSTS)

    def test_userinfo_refused_without_echo(self, filename, secret):
        module = _load(filename)
        with pytest.raises(module.ConfigError) as exc:
            module.check_qdrant_url(f"http://user:{secret}@127.0.0.1:6333",
                                    module.DEFAULT_QDRANT_ALLOWED_HOSTS)
        assert secret not in str(exc.value)

    def test_query_string_is_fine(self, filename):
        module = _load(filename)
        module.check_qdrant_url("http://127.0.0.1:6333/collections/c/points?wait=true",
                                module.DEFAULT_QDRANT_ALLOWED_HOSTS)

    def test_empty_allowlist_refuses_everything(self, filename):
        module = _load(filename)
        with pytest.raises(module.ConfigError):
            module.check_qdrant_url("http://127.0.0.1:6333", ())


@pytest.mark.parametrize("filename", MODULES)
class TestAllowedHostsSetting:
    def test_default_hosts(self, filename):
        module = _load(filename)
        assert module.DEFAULT_QDRANT_ALLOWED_HOSTS == ("localhost", "127.0.0.1", "::1", "qdrant")

    def test_no_key_source_unbound(self, filename, monkeypatch):
        assert _load(filename).qdrant_key_hosts("QDRANT_API_KEY") is None

    def test_env_key_unbound_by_default(self, filename, monkeypatch, secret):
        monkeypatch.setenv("QDRANT_API_KEY", secret)
        assert _load(filename).qdrant_key_hosts("QDRANT_API_KEY") is None

    def test_file_key_gets_the_default(self, filename, key_file):
        module = _load(filename)
        assert module.qdrant_key_hosts("QDRANT_API_KEY") == module.DEFAULT_QDRANT_ALLOWED_HOSTS

    def test_parsed_and_normalised(self, filename, monkeypatch):
        monkeypatch.setenv(SETTING, " Qdrant.Internal, [::1]\t10.0.0.5 ,,")
        assert _load(filename).qdrant_key_hosts("QDRANT_API_KEY") == (
            "qdrant.internal", "::1", "10.0.0.5"
        )

    def test_separators_only_binds_to_nothing(self, filename, monkeypatch):
        monkeypatch.setenv(SETTING, " , ")
        assert _load(filename).qdrant_key_hosts("QDRANT_API_KEY") == ()

    def test_blank_is_unset(self, filename, monkeypatch, key_file):
        monkeypatch.setenv(SETTING, "   ")
        module = _load(filename)
        assert module.qdrant_key_hosts("QDRANT_API_KEY") == module.DEFAULT_QDRANT_ALLOWED_HOSTS


class TestSharedCodeIsIdentical:
    @pytest.mark.parametrize(
        "name",
        ["qdrant_key_hosts", "check_qdrant_url", "qdrant_request", "QdrantRedirectRefused",
         "_normalise_host"],
    )
    def test_same_source_in_server_and_ingest(self, name):
        server = _load("server.py")
        ingest = _load("ingest.py")
        assert inspect.getsource(getattr(server, name)) == inspect.getsource(getattr(ingest, name))

    def test_same_constants(self):
        server = _load("server.py")
        ingest = _load("ingest.py")
        assert server.DEFAULT_QDRANT_ALLOWED_HOSTS == ingest.DEFAULT_QDRANT_ALLOWED_HOSTS
        assert server.QDRANT_ALLOWED_HOSTS_SETTING == ingest.QDRANT_ALLOWED_HOSTS_SETTING == SETTING
