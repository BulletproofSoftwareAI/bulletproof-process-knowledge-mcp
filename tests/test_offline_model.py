"""Offline embedding model: EMBEDDING_MODEL_DIR and the fetch_model.py tool.

No test here reaches the network. The model used is a tiny ONNX graph and a
word-level tokenizer built by the tests themselves, so fastembed's real loading
path (tokenizer, ONNX session, pooling) runs without the 87 MiB model. Every
test that loads a model blocks socket connections and asserts none was tried.

Set PK_TEST_REAL_MODEL_DIR to a directory prepared with
`python fetch_model.py --dest DIR` to also run the one test that embeds with
the real model (skipped otherwise, and in CI).

Run with:  python -m pytest
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import math
import os
import socket
import struct
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
TINY_DIM = 4

_counter = 0


def _load(filename: str):
    """Import a fresh copy of server.py or ingest.py, reading the current env."""
    global _counter
    _counter += 1
    name = f"_pk_offline_{Path(filename).stem}_{_counter}"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# A tiny model fastembed can load: hand-encoded ONNX protobuf + tokenizer files
# ---------------------------------------------------------------------------


def _varint(n: int) -> bytes:
    out = bytearray()
    n &= (1 << 64) - 1
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _pb_bytes(field: int, value: bytes | str) -> bytes:
    if isinstance(value, str):
        value = value.encode()
    return _varint((field << 3) | 2) + _varint(len(value)) + value


_FLOAT, _INT64 = 1, 7  # onnx.TensorProto.DataType


def _value_info(name: str, elem_type: int, dims: list) -> bytes:
    shape = b"".join(
        _pb_bytes(1, _pb_bytes(2, d) if isinstance(d, str) else _pb_int(1, d))
        for d in dims
    )
    tensor_type = _pb_int(1, elem_type) + _pb_bytes(2, shape)
    return _pb_bytes(1, name) + _pb_bytes(2, _pb_bytes(1, tensor_type))


def _node(op: str, inputs: list[str], outputs: list[str], attrs: bytes = b"") -> bytes:
    return (
        b"".join(_pb_bytes(1, i) for i in inputs)
        + b"".join(_pb_bytes(2, o) for o in outputs)
        + _pb_bytes(4, op)
        + attrs
    )


def _tensor(name: str, data_type: int, dims: list[int], raw: bytes) -> bytes:
    return (
        b"".join(_pb_int(1, d) for d in dims)
        + _pb_int(2, data_type)
        + _pb_bytes(8, name)
        + _pb_bytes(9, raw)
    )


def tiny_onnx(dim: int = TINY_DIM) -> bytes:
    """last_hidden_state[b, s, :] = input_ids[b, s] * (1..dim) + 0.5 (opset 13)."""
    cast_to_float = _pb_bytes(5, _pb_bytes(1, "to") + _pb_int(3, _FLOAT) + _pb_int(20, 2))
    nodes = [
        _node("Cast", ["input_ids"], ["ids_f"], cast_to_float),
        _node("Unsqueeze", ["ids_f", "axes"], ["ids_3d"]),
        _node("Mul", ["ids_3d", "weight"], ["scaled"]),
        _node("Add", ["scaled", "bias"], ["last_hidden_state"]),
    ]
    inits = [
        _tensor("axes", _INT64, [1], struct.pack("<q", 2)),
        _tensor("weight", _FLOAT, [dim], struct.pack(f"<{dim}f", *range(1, dim + 1))),
        _tensor("bias", _FLOAT, [dim], struct.pack(f"<{dim}f", *[0.5] * dim)),
    ]
    graph = (
        b"".join(_pb_bytes(1, n) for n in nodes)
        + _pb_bytes(2, "tiny")
        + b"".join(_pb_bytes(5, t) for t in inits)
        + _pb_bytes(11, _value_info("input_ids", _INT64, ["batch", "seq"]))
        + _pb_bytes(11, _value_info("attention_mask", _INT64, ["batch", "seq"]))
        + _pb_bytes(12, _value_info("last_hidden_state", _FLOAT, ["batch", "seq", dim]))
    )
    # ir_version 8, producer, graph, opset_import { version 13 }
    return _pb_int(1, 8) + _pb_bytes(2, "pk-tests") + _pb_bytes(7, graph) + _pb_bytes(8, _pb_int(2, 13))


TINY_MODEL_FILES = (
    "config.json",
    "model.onnx",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)


def write_tiny_model(directory: Path) -> Path:
    """Write the files fastembed loads for the default model, in tiny form."""
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    vocab = {"[UNK]": 0, "[PAD]": 1, "hello": 2, "world": 3, "ssh": 4}
    tokenizer = Tokenizer(WordLevel(vocab, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    directory.mkdir(parents=True, exist_ok=True)
    tokenizer.save(str(directory / "tokenizer.json"))
    (directory / "tokenizer_config.json").write_text(
        json.dumps({"model_max_length": 32, "pad_token": "[PAD]"})
    )
    (directory / "special_tokens_map.json").write_text(
        json.dumps({"unk_token": "[UNK]", "pad_token": "[PAD]"})
    )
    (directory / "config.json").write_text(json.dumps({"pad_token_id": 1}))
    (directory / "model.onnx").write_bytes(tiny_onnx())
    return directory


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Refuse every socket connection and name resolution; record each attempt.

    Autouse, so no test in this file can download a model whatever the code
    under test does; tests that assert "no attempt" request it by name.
    """
    attempts: list[str] = []

    def refuse(kind):
        def _refuse(*args, **kwargs):
            attempts.append(f"{kind}{args[1:] if kind.startswith('socket.') else args}")
            raise OSError(f"network blocked by test: {kind}")

        return _refuse

    monkeypatch.setattr(socket.socket, "connect", refuse("socket.connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("socket.connect_ex"))
    monkeypatch.setattr(socket, "create_connection", refuse("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    return attempts


@pytest.fixture(autouse=True)
def _restore_hf_switches(monkeypatch):
    """The offline path sets HF_HUB_* switches process-wide; undo them per test."""
    for var in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "EMBEDDING_MODEL_DIR",
                "EMBEDDING_MODEL", "QDRANT_API_KEY", "QDRANT_API_KEY_FILE"):
        monkeypatch.delenv(var, raising=False)
    from huggingface_hub import constants

    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", constants.HF_HUB_OFFLINE)
    monkeypatch.setattr(constants, "HF_HUB_DISABLE_TELEMETRY", constants.HF_HUB_DISABLE_TELEMETRY)


@pytest.fixture
def tiny_model(tmp_path) -> Path:
    return write_tiny_model(tmp_path / "model")


MODULES = ["server.py", "ingest.py"]


def _embed(module, text: str) -> list[float]:
    return module.embed(text)


# ---------------------------------------------------------------------------
# EMBEDDING_MODEL_DIR
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", MODULES)
class TestEmbeddingModelDir:
    """With EMBEDDING_MODEL_DIR set, the model comes from that directory and
    nothing is downloaded; a directory that cannot work is an error, never a
    silent fallback to the network."""

    def test_embeds_from_a_prepared_directory_with_the_network_blocked(
        self, filename, tiny_model, no_network, monkeypatch
    ):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        vec = _embed(module, "hello world")
        assert len(vec) == TINY_DIM
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5)
        assert _embed(module, "ssh") != vec  # the model really ran on the text
        assert no_network == []

    def test_loading_writes_nothing_into_the_directory(
        self, filename, tiny_model, no_network, monkeypatch
    ):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        assert len(_embed(_load(filename), "hello")) == TINY_DIM  # this model, not a cached one
        assert sorted(p.name for p in tiny_model.iterdir()) == sorted(TINY_MODEL_FILES)

    def test_an_absent_directory_fails_without_a_connection_attempt(
        self, filename, tmp_path, no_network, monkeypatch
    ):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tmp_path / "absent"))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="EMBEDDING_MODEL_DIR"):
            _embed(module, "hello")
        assert no_network == []

    @pytest.mark.parametrize("missing", TINY_MODEL_FILES)
    def test_a_missing_file_is_named_and_nothing_is_downloaded(
        self, filename, tiny_model, no_network, monkeypatch, missing
    ):
        (tiny_model / missing).unlink()
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match=missing.replace(".", r"\.")):
            _embed(module, "hello")
        assert no_network == []

    def test_an_empty_file_counts_as_missing(self, filename, tiny_model, no_network, monkeypatch):
        (tiny_model / "tokenizer.json").write_bytes(b"")
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match=r"tokenizer\.json"):
            _embed(module, "hello")

    def test_a_symlinked_file_is_refused(self, filename, tiny_model, tmp_path, monkeypatch):
        real = tmp_path / "elsewhere.onnx"
        (tiny_model / "model.onnx").rename(real)
        (tiny_model / "model.onnx").symlink_to(real)
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match=r"model\.onnx"):
            _embed(module, "hello")

    def test_a_symlinked_directory_is_refused(self, filename, tiny_model, tmp_path, monkeypatch):
        link = tmp_path / "link"
        link.symlink_to(tiny_model, target_is_directory=True)
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(link))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="EMBEDDING_MODEL_DIR"):
            _embed(module, "hello")

    def test_a_file_is_not_a_directory(self, filename, tiny_model, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model / "config.json"))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="not a directory"):
            _embed(module, "hello")

    def test_a_relative_path_is_refused(self, filename, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", "relative/model")
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="absolute"):
            _embed(module, "hello")

    def test_an_unsupported_model_name_is_an_error(self, filename, tiny_model, no_network, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        monkeypatch.setenv("EMBEDDING_MODEL", "example/not-a-fastembed-model")
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="example/not-a-fastembed-model"):
            _embed(module, "hello")
        assert no_network == []

    def test_a_corrupt_model_file_is_a_config_error(self, filename, tiny_model, no_network, monkeypatch):
        (tiny_model / "model.onnx").write_bytes(b"not an onnx graph")
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        with pytest.raises(module.ConfigError, match="EMBEDDING_MODEL_DIR"):
            _embed(module, "hello")
        assert no_network == []

    def test_huggingface_offline_switches_are_set(self, filename, tiny_model, monkeypatch):
        from huggingface_hub import constants

        monkeypatch.setattr(constants, "HF_HUB_OFFLINE", False)
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        _embed(_load(filename), "hello")
        assert os.environ["HF_HUB_OFFLINE"] == "1"
        assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"
        # huggingface_hub reads HF_HUB_OFFLINE once, at import; it was already
        # imported here, so the module constant must have been switched too.
        assert constants.HF_HUB_OFFLINE is True
        assert constants.is_offline_mode() is True

    def test_fastembed_is_given_the_directory_and_local_files_only(
        self, filename, tiny_model, monkeypatch
    ):
        import fastembed

        calls: list[dict] = []

        class Recorder:
            list_supported_models = staticmethod(fastembed.TextEmbedding.list_supported_models)

            def __init__(self, **kwargs):
                calls.append(kwargs)

        monkeypatch.setattr(fastembed, "TextEmbedding", Recorder)
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        module = _load(filename)
        module.load_offline_embedder(DEFAULT_MODEL, str(tiny_model))
        assert calls == [
            {
                "model_name": DEFAULT_MODEL,
                "specific_model_path": str(tiny_model),
                "cache_dir": str(tiny_model),
                "local_files_only": True,
            }
        ]

    def test_unset_keeps_the_default_download_path(self, filename, monkeypatch):
        import fastembed

        calls: list[dict] = []

        class Recorder:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            def embed(self, texts):
                return iter([_Vec([0.0])])

        monkeypatch.setattr(fastembed, "TextEmbedding", Recorder)
        _embed(_load(filename), "hello")
        assert calls == [{"model_name": DEFAULT_MODEL}]
        assert "HF_HUB_OFFLINE" not in os.environ


class _Vec(list):
    def tolist(self):
        return list(self)


class TestStartupChecks:
    """A model directory that cannot work stops the process at start, before it
    serves a request or contacts Qdrant."""

    def test_server_exits_at_start_on_an_absent_directory(
        self, tmp_path, no_network, monkeypatch, caplog
    ):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tmp_path / "absent"))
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
        assert "EMBEDDING_MODEL_DIR" in caplog.text
        assert no_network == []

    def test_server_loads_the_model_before_serving(self, tiny_model, no_network, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tiny_model))
        server = _load("server.py")
        seen: list[object] = []

        async def fake_stdio():
            seen.append(server._embedder)

        monkeypatch.setattr(server, "run_stdio", fake_stdio)
        monkeypatch.setattr(sys, "argv", ["server.py"])
        server.main()
        assert seen and seen[0] is not None
        assert no_network == []

    def test_server_cli_mode_also_checks_at_start(self, tmp_path, no_network, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tmp_path / "absent"))
        server = _load("server.py")
        monkeypatch.setattr(sys, "argv", ["server.py", "query", '{"query": "x"}'])
        with pytest.raises(SystemExit) as exc:
            server.main()
        assert exc.value.code == 2

    def test_ingest_exits_before_contacting_qdrant(self, tmp_path, no_network, monkeypatch, capsys):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tmp_path / "absent"))
        ingest = _load("ingest.py")

        class NoHTTP:
            def __getattr__(self, name):
                raise AssertionError(f"ingest called requests.{name} before the model check")

        monkeypatch.setattr(ingest, "requests", NoHTTP())
        code = ingest.main(["--knowledge-root", str(REPO_ROOT / "examples" / "knowledge")])
        assert code == 2
        assert "EMBEDDING_MODEL_DIR" in capsys.readouterr().err
        assert no_network == []

    def test_ingest_dry_run_does_not_need_the_model(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL_DIR", str(tmp_path / "absent"))
        ingest = _load("ingest.py")
        code = ingest.main(
            ["--knowledge-root", str(REPO_ROOT / "examples" / "knowledge"), "--dry-run"]
        )
        assert code == 0


class TestSharedCodeIsIdentical:
    """server.py ships alone in the Docker image, so the offline-model helpers
    are copied into ingest.py rather than imported. The copies must not drift."""

    @pytest.mark.parametrize(
        "name", ["ConfigError", "check_model_dir", "force_hf_offline", "load_offline_embedder"]
    )
    def test_same_source_in_server_and_ingest(self, name):
        server = _load("server.py")
        ingest = _load("ingest.py")
        assert inspect.getsource(getattr(server, name)) == inspect.getsource(getattr(ingest, name))

    def test_same_constants(self):
        server = _load("server.py")
        ingest = _load("ingest.py")
        assert server.OFFLINE_MODEL_FILES == ingest.OFFLINE_MODEL_FILES
        assert server.HF_OFFLINE_SWITCHES == ingest.HF_OFFLINE_SWITCHES


@pytest.mark.skipif(
    not os.environ.get("PK_TEST_REAL_MODEL_DIR"),
    reason="set PK_TEST_REAL_MODEL_DIR to a directory made by fetch_model.py",
)
def test_real_model_embeds_offline(no_network, monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL_DIR", os.environ["PK_TEST_REAL_MODEL_DIR"])
    server = _load("server.py")
    vec = server.embed("rotate SSH host keys")
    assert len(vec) == 384
    assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5)
    assert no_network == []
