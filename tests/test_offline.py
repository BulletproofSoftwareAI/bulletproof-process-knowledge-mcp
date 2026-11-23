"""Offline unit tests — no Qdrant, no network, no embedding model.

These cover the parts of the server that must behave correctly when the vector
backend is unreachable, plus the ingest contract that has to stay byte-identical
to what the server expects.

Run with:  python -m pytest
"""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import secrets
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples" / "knowledge"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def server():
    return _load("_pk_server", "server.py")


@pytest.fixture(scope="module")
def ingest():
    return _load("_pk_ingest", "ingest.py")


# ---------------------------------------------------------------------------
# Ingest / server contract
# ---------------------------------------------------------------------------


class TestPointIdContract:
    """ingest.py must derive point ids exactly as server.q_lookup() does.

    If these drift, the server's UUID5 fast path silently misses every record
    the ingest script wrote.
    """

    def test_namespace_matches(self, server, ingest):
        assert ingest.NAMESPACE == server.NAMESPACE

    def test_collection_name_matches(self, server, ingest):
        assert ingest.COLLECTION == server.COLLECTION

    @pytest.mark.parametrize(
        ("domain", "record_id"),
        [
            ("security.cis_controls", "SEC-CIS-001"),
            ("development.release", "DEV-REL-001"),
            ("a.b.c", "ID-WITH-DASHES-123"),
        ],
    )
    def test_point_id_matches_server_derivation(self, server, ingest, domain, record_id):
        expected = str(
            uuid.uuid5(server.NAMESPACE, f"process_knowledge://{domain}/{record_id}")
        )
        assert ingest.point_id(domain, record_id) == expected

    def test_point_id_is_deterministic(self, ingest):
        first = ingest.point_id("security.cis_controls", "SEC-CIS-001")
        second = ingest.point_id("security.cis_controls", "SEC-CIS-001")
        assert first == second

    def test_distinct_records_get_distinct_ids(self, ingest):
        a = ingest.point_id("security.cis_controls", "SEC-CIS-001")
        b = ingest.point_id("security.cis_controls", "SEC-CIS-002")
        c = ingest.point_id("security.other", "SEC-CIS-001")
        assert len({a, b, c}) == 3

    def test_default_qdrant_url_agrees_with_server(self, monkeypatch):
        # Both must FALL BACK to Qdrant's standard HTTP REST port when
        # QDRANT_URL is unset. Reload with the variable removed so a value
        # exported in the developer's shell does not mask the default.
        monkeypatch.delenv("QDRANT_URL", raising=False)
        server = _load("_pk_server_nodefault", "server.py")
        ingest = _load("_pk_ingest_nodefault", "ingest.py")
        assert ingest.QDRANT_URL == "http://localhost:6333"
        assert server.Config.QDRANT_URL == "http://localhost:6333"

    def test_default_embedding_model_matches_server(self, server, ingest):
        # all-MiniLM-L6-v2 produces 384-dim vectors; the collection's size is
        # measured from the model (see TestIngestCollectionCreation).
        assert "MiniLM-L6" in ingest.EMBEDDING_MODEL
        assert ingest.EMBEDDING_MODEL == server.Config.EMBEDDING_MODEL


# ---------------------------------------------------------------------------
# Shipped examples
# ---------------------------------------------------------------------------


class TestExamples:
    """The examples must actually load and satisfy their own schema."""

    def test_examples_directory_exists(self):
        assert EXAMPLES.is_dir(), "examples/knowledge/ is missing"

    def test_schema_file_exists(self):
        assert (EXAMPLES / "_schema.yaml").is_file()

    def test_records_load(self, ingest):
        pairs = ingest.load_records(EXAMPLES)
        assert len(pairs) >= 3, "expected several example records"

    def test_records_pass_ingest_validation(self, ingest):
        pairs = ingest.load_records(EXAMPLES)
        problems = [p for rec, src in pairs for p in ingest.validate(rec, src)]
        assert problems == [], f"example records failed validation: {problems}"

    def test_every_record_has_embeddable_text(self, ingest):
        for record, _ in ingest.load_records(EXAMPLES):
            assert ingest.embedding_text(record), f"{record['id']} embeds to nothing"

    def test_schema_underscore_file_is_not_ingested(self, ingest):
        # _schema.yaml must be skipped, not treated as a record file.
        ids = [rec["id"] for rec, _ in ingest.load_records(EXAMPLES)]
        assert "version" not in ids

    def test_examples_cover_each_knowledge_type(self, ingest):
        types = {rec["knowledge_type"] for rec, _ in ingest.load_records(EXAMPLES)}
        assert {"rule", "sop", "edge_case", "decision_tree"} <= types

    def test_example_types_all_declared_in_schema(self, server, ingest, monkeypatch):
        monkeypatch.setattr(
            server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml", raising=False
        )
        declared = set(server.load_schema().get("knowledge_types", {}))
        used = {rec["knowledge_type"] for rec, _ in ingest.load_records(EXAMPLES)}
        assert used <= declared

    def test_schema_required_fields_satisfied_by_examples(self, server, ingest, monkeypatch):
        monkeypatch.setattr(
            server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml", raising=False
        )
        schema = server.load_schema()
        for record, source in ingest.load_records(EXAMPLES):
            required = schema["knowledge_types"][record["knowledge_type"]][
                "required_fields"
            ]
            missing = [f for f in required if f not in record]
            assert not missing, f"{record['id']} in {source} missing {missing}"


# ---------------------------------------------------------------------------
# Type inference
# ---------------------------------------------------------------------------


class TestInferType:
    @pytest.mark.parametrize(
        ("candidate", "expected"),
        [
            ({"condition": "c", "action": "a"}, "rule"),
            ({"root": {"question": "q"}}, "decision_tree"),
            ({"steps": ["one", "two"]}, "sop"),
            (
                {"scenario": "s", "standard_behavior": "b", "exception": "e"},
                "edge_case",
            ),
            ({"name": "nothing identifying"}, None),
        ],
    )
    def test_infers_expected_type(self, server, candidate, expected):
        assert server._infer_type(candidate) == expected

    def test_shipped_examples_infer_their_declared_type(self, server, ingest):
        for record, _ in ingest.load_records(EXAMPLES):
            inferred = server._infer_type(record)
            assert inferred == record["knowledge_type"], (
                f"{record['id']} declares {record['knowledge_type']} "
                f"but infers as {inferred}"
            )


# ---------------------------------------------------------------------------
# Validation with the backend unavailable
# ---------------------------------------------------------------------------


class TestValidateOffline:
    """process_validate must still do schema work when Qdrant is unreachable.

    Duplicate detection needs the vector backend, but a missing backend must
    degrade to "no suggestions" rather than failing the whole call.
    """

    @pytest.fixture(autouse=True)
    def _point_at_dead_backend(self, server, monkeypatch):
        monkeypatch.setattr(
            server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml", raising=False
        )
        # Reserved, closed port — connections fail immediately.
        monkeypatch.setattr(
            server.Config, "QDRANT_URL", "http://127.0.0.1:1", raising=False
        )

    def _candidate(self, **overrides):
        base = {
            "id": "SEC-TEST-001",
            "knowledge_type": "rule",
            "name": "Test rule",
            "domain": "security.cis_controls",
            "condition": "a condition",
            "action": "an action",
            "source": "unit-test",
            "effective_date": "2026-01-01",
            "status": "active",
        }
        base.update(overrides)
        return base

    def test_complete_record_is_valid_without_backend(self, server):
        out = server.tool_process_validate(
            {"candidate": self._candidate(), "target_domain": "security"}
        )
        assert out["valid"] is True
        assert out["errors"] == []

    def test_no_suggestions_when_backend_is_down(self, server):
        out = server.tool_process_validate(
            {"candidate": self._candidate(), "target_domain": "security"}
        )
        # Duplicate detection is skipped, not fatal.
        assert out["suggestions"] == []

    def test_missing_required_field_is_reported(self, server):
        candidate = self._candidate()
        del candidate["action"]
        out = server.tool_process_validate(
            {"candidate": candidate, "target_domain": "security"}
        )
        assert out["valid"] is False
        assert any("action" in e for e in out["errors"])

    def test_unknown_knowledge_type_is_reported(self, server):
        out = server.tool_process_validate(
            {
                "candidate": self._candidate(knowledge_type="not_a_real_type"),
                "target_domain": "security",
            }
        )
        assert out["valid"] is False
        assert any("Unknown knowledge_type" in e for e in out["errors"])

    def test_invalid_arguments_are_rejected(self, server):
        out = server.tool_process_validate({"candidate": "not-a-mapping"})
        assert out["error"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# Schema loader
# ---------------------------------------------------------------------------


class TestLoadSchema:
    def test_missing_schema_returns_empty_dict(self, server, monkeypatch, tmp_path):
        monkeypatch.setattr(
            server.Config, "SCHEMA_PATH", tmp_path / "absent.yaml", raising=False
        )
        assert server.load_schema() == {}

    def test_malformed_schema_returns_empty_dict(self, server, monkeypatch, tmp_path):
        bad = tmp_path / "bad.yaml"
        bad.write_text("{[not valid yaml")
        monkeypatch.setattr(server.Config, "SCHEMA_PATH", bad, raising=False)
        assert server.load_schema() == {}

    def test_example_schema_declares_all_four_types(self, server, monkeypatch):
        monkeypatch.setattr(
            server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml", raising=False
        )
        types = server.load_schema().get("knowledge_types", {})
        assert set(types) == {"rule", "decision_tree", "sop", "edge_case"}


# ---------------------------------------------------------------------------
# Audit emitter
# ---------------------------------------------------------------------------


class TestAuditOffline:
    def test_audit_is_noop_when_unconfigured(self, server, monkeypatch):
        monkeypatch.setattr(server.Config, "AUDIT_BUS_URL", None, raising=False)
        server.audit("process_query", {"query": "x"}, "ok")  # must not raise

    def test_audit_swallows_unreachable_bus(self, server, monkeypatch):
        monkeypatch.setattr(
            server.Config, "AUDIT_BUS_URL", "http://127.0.0.1:1/bus", raising=False
        )
        server.audit("process_query", {"query": "x"}, "ok")  # must not raise


# ---------------------------------------------------------------------------
# q_lookup domain scoping (round-2 adversarial review)
# ---------------------------------------------------------------------------


class _FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"unexpected status {self.status_code}")


def _point(record_id: str, domain: str) -> dict:
    return {"id": f"pt-{record_id}-{domain}", "payload": {"id": record_id, "domain": domain}}


@pytest.fixture()
def scroll_only(server, monkeypatch):
    """Force q_lookup down its scroll path and control what the scroll returns.

    The UUID5 fast path is made to miss so every test exercises the post-filter,
    which is where the domain constraint was being dropped.
    """

    def install(points: list[dict]):
        monkeypatch.setattr(
            server.requests, "get", lambda *a, **k: _FakeResponse({}, status_code=404)
        )
        monkeypatch.setattr(
            server.requests,
            "post",
            lambda *a, **k: _FakeResponse({"result": {"points": points}}),
        )

    return install


class TestQLookupDomainScoping:
    """A caller-supplied domain is a constraint, not a hint.

    q_lookup() used to fall through to points[0] whenever the domain post-filter
    matched nothing, handing back a record from an unrelated domain under the
    record id the caller asked for.
    """

    def test_returns_none_when_no_point_is_in_the_requested_root_domain(
        self, server, scroll_only
    ):
        scroll_only([_point("REQ-001", "security"), _point("REQ-001", "finance")])
        assert server.q_lookup("REQ-001", domain="engineering") is None

    def test_returns_none_when_no_point_is_in_the_requested_dotted_domain(
        self, server, scroll_only
    ):
        # Dotted domains skipped the post-filter entirely after the UUID5 miss.
        scroll_only([_point("REQ-001", "security"), _point("REQ-001", "finance")])
        assert server.q_lookup("REQ-001", domain="engineering.backend") is None

    def test_returns_the_matching_domain_not_the_first_point(self, server, scroll_only):
        scroll_only([_point("REQ-001", "finance"), _point("REQ-001", "engineering")])
        result = server.q_lookup("REQ-001", domain="engineering")
        assert result is not None
        assert result["payload"]["domain"] == "engineering"

    def test_sub_domains_still_satisfy_a_root_domain_request(self, server, scroll_only):
        scroll_only([_point("REQ-001", "finance"), _point("REQ-001", "engineering.backend")])
        result = server.q_lookup("REQ-001", domain="engineering")
        assert result is not None
        assert result["payload"]["domain"] == "engineering.backend"

    def test_prefix_collision_does_not_count_as_a_match(self, server, scroll_only):
        # "engineeringops" must not satisfy a request scoped to "engineering".
        scroll_only([_point("REQ-001", "engineeringops")])
        assert server.q_lookup("REQ-001", domain="engineering") is None

    def test_no_domain_still_returns_the_first_point(self, server, scroll_only):
        scroll_only([_point("REQ-001", "finance"), _point("REQ-001", "engineering")])
        result = server.q_lookup("REQ-001")
        assert result is not None
        assert result["payload"]["domain"] == "finance"

    def test_empty_scroll_returns_none(self, server, scroll_only):
        scroll_only([])
        assert server.q_lookup("REQ-001", domain="engineering") is None


# ---------------------------------------------------------------------------
# Release fix round 2026-11-04
# ---------------------------------------------------------------------------


def _validate_text_sent_to_search(server, monkeypatch, candidate) -> str | None:
    """Run process_validate and return the text it passes to q_search."""
    seen: list[str] = []

    def fake_search(text, domain=None, limit=5):
        seen.append(text)
        return []

    monkeypatch.setattr(server, "q_search", fake_search)
    server.tool_process_validate({"candidate": candidate, "target_domain": "x"})
    return seen[0] if seen else None


class TestEmbeddingTextContract:
    """process_validate must embed a candidate exactly as ingest.py embeds a
    stored record, or real duplicates score lower than they should and slip
    under DUPLICATE_THRESHOLD (an SOP candidate used to embed only its name).
    """

    def test_validate_embeds_every_example_like_ingest(self, server, ingest, monkeypatch):
        for record, _ in ingest.load_records(EXAMPLES):
            sent = _validate_text_sent_to_search(server, monkeypatch, dict(record))
            assert sent == ingest.embedding_text(record), record["id"]

    @pytest.mark.parametrize(
        "candidate",
        [
            {"name": "n", "steps": ["one", "two"]},
            {"name": "n", "scenario": "s", "standard_behavior": "b", "exception": "e"},
            {"name": None, "condition": "c", "action": "a"},
            {"name": 7, "condition": "c", "action": "a"},
        ],
    )
    def test_server_and_ingest_text_functions_agree(self, server, ingest, candidate):
        assert server.embedding_text(candidate) == ingest.embedding_text(candidate)


class TestValidateTypeGuards:
    """Inputs that pass Pydantic must not raise inside process_validate."""

    @pytest.fixture(autouse=True)
    def _offline(self, server, monkeypatch):
        monkeypatch.setattr(server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml")
        monkeypatch.setattr(server, "q_search", lambda *a, **k: [])

    def test_non_string_knowledge_type_and_domain(self, server):
        out = server.tool_process_validate(
            {"candidate": {"knowledge_type": ["rule"], "domain": 5}, "target_domain": "x"}
        )
        assert out["valid"] is False
        assert any("knowledge_type must be a string" in e for e in out["errors"])
        assert any("domain must be a string" in e for e in out["errors"])

    def test_dict_knowledge_type(self, server):
        out = server.tool_process_validate(
            {"candidate": {"knowledge_type": {"a": 1}}, "target_domain": "x"}
        )
        assert out["valid"] is False

    # Falsy non-strings slipped past `if cand_domain and ...` (and the
    # knowledge_type `or` chain), so 0, False, [] and {} were silently treated
    # as "no domain" / "infer the type" instead of being reported.
    NON_STRINGS = [0, False, [], {}, None, 1.5]

    @pytest.mark.parametrize("value", NON_STRINGS, ids=repr)
    def test_every_non_string_domain_is_reported(self, server, value):
        cand = {"knowledge_type": "rule", "id": "r1", "name": "n",
                "condition": "c", "action": "a", "domain": value}
        out = server.tool_process_validate({"candidate": cand, "target_domain": "x"})
        assert out["valid"] is False
        assert "domain must be a string" in out["errors"]
        assert not any(s.get("type") == "domain_mismatch" for s in out["suggestions"])

    @pytest.mark.parametrize("key", ["knowledge_type", "type"])
    @pytest.mark.parametrize("value", NON_STRINGS, ids=repr)
    def test_every_non_string_knowledge_type_is_reported(self, server, key, value):
        # Shaped like a rule, so before the fix a falsy value fell through to
        # _infer_type and the candidate validated as a rule with no error.
        cand = {key: value, "id": "r1", "name": "n", "condition": "c",
                "action": "a", "domain": "x"}
        out = server.tool_process_validate({"candidate": cand, "target_domain": "x"})
        assert out["valid"] is False
        assert "knowledge_type must be a string" in out["errors"]

    def test_string_domain_and_absent_domain_are_not_errors(self, server):
        base = {"knowledge_type": "rule", "id": "r1", "name": "n",
                "condition": "c", "action": "a"}
        for cand in (base, {**base, "domain": ""}, {**base, "domain": "x.sub"}):
            out = server.tool_process_validate({"candidate": cand, "target_domain": "x"})
            assert not any("must be a string" in e for e in out["errors"]), cand

    def test_dispatch_turns_unexpected_exceptions_into_typed_errors(
        self, server, monkeypatch
    ):
        def boom(raw):
            raise RuntimeError("internal detail that must not reach the caller")

        monkeypatch.setattr(server, "tool_process_query", boom)
        out = server._dispatch_tool("process_query", {"query": "q"})
        assert out == {"error": "internal_error"}


class TestCandidateSizeBound:
    """`candidate` is the one tool input that had no size bound."""

    @pytest.fixture(autouse=True)
    def _offline(self, server, monkeypatch):
        monkeypatch.setattr(server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml")
        monkeypatch.setattr(server, "q_search", lambda *a, **k: [])

    def test_oversized_candidate_is_rejected(self, server):
        limit = getattr(server, "MAX_CANDIDATE_CHARS", 50_000)
        big = {"knowledge_type": "rule", "name": "x" * (limit + 1)}
        out = server.tool_process_validate({"candidate": big, "target_domain": "x"})
        assert out.get("error") == "invalid_arguments"

    def test_candidate_at_the_limit_is_accepted(self, server):
        limit = getattr(server, "MAX_CANDIDATE_CHARS", 50_000)
        cand = {"name": ""}
        cand["name"] = "x" * (limit - len(json.dumps(cand)))
        assert len(json.dumps(cand)) == limit
        out = server.tool_process_validate({"candidate": cand, "target_domain": "x"})
        assert "error" not in out

    def test_candidate_one_char_over_the_limit_is_rejected(self, server):
        # Pins the cut-off exactly: with the at-limit test above, moving the
        # bound by one character in either direction fails one of the two.
        limit = getattr(server, "MAX_CANDIDATE_CHARS", 50_000)
        cand = {"name": ""}
        cand["name"] = "x" * (limit + 1 - len(json.dumps(cand)))
        assert len(json.dumps(cand)) == limit + 1
        out = server.tool_process_validate({"candidate": cand, "target_domain": "x"})
        assert out.get("error") == "invalid_arguments"


class TestQdrantUrlTrailingSlash:
    def test_server_strips_trailing_slash_like_ingest(self, monkeypatch):
        monkeypatch.setenv("QDRANT_URL", "http://qdrant.example:6333/")
        srv = _load("_pk_server_slash", "server.py")
        ing = _load("_pk_ingest_slash", "ingest.py")
        assert srv.Config.QDRANT_URL == ing.QDRANT_URL == "http://qdrant.example:6333"

        urls: list[str] = []

        def fake_post(url, **kwargs):
            urls.append(url)
            return _FakeResponse({"result": []})

        monkeypatch.setattr(srv, "embed", lambda text: [0.0])
        monkeypatch.setattr(srv.requests, "post", fake_post)
        srv.q_search("q")
        assert urls == [
            "http://qdrant.example:6333/collections/process_knowledge/points/search"
        ]


class TestQLookupScrollPaging:
    """A domain-scoped lookup must not stop after the first scroll page."""

    def test_finds_match_beyond_the_first_page(self, server, monkeypatch):
        points = [_point("REQ-001", f"other{i}") for i in range(6)]
        points.append(_point("REQ-001", "engineering"))

        def fake_post(url, json=None, **kwargs):
            # Serve short pages (at most 5 points) whatever limit is asked
            # for, so only real paging over next_page_offset reaches the match.
            start = json.get("offset") or 0
            page = points[start : start + min(json["limit"], 5)]
            nxt = start + len(page)
            return _FakeResponse(
                {"result": {"points": page,
                            "next_page_offset": nxt if nxt < len(points) else None}}
            )

        monkeypatch.setattr(
            server.requests, "get", lambda *a, **k: _FakeResponse({}, status_code=404)
        )
        monkeypatch.setattr(server.requests, "post", fake_post)
        result = server.q_lookup("REQ-001", domain="engineering")
        assert result is not None
        assert result["payload"]["domain"] == "engineering"


class _IngestHTTP:
    """Records ingest.py's Qdrant calls; index creation can be made to fail."""

    def __init__(self, index_status: int = 200):
        self.index_status = index_status
        self.puts: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        return _FakeResponse({}, status_code=404)  # collection does not exist yet

    def put(self, url, json=None, **kwargs):
        self.puts.append((url, json))
        status = self.index_status if url.endswith("/index") else 200
        return _FakeResponse({}, status_code=status)


class TestIngestCollectionCreation:
    def test_vector_size_comes_from_the_embedding_model(self, ingest, monkeypatch):
        http = _IngestHTTP()
        monkeypatch.setattr(ingest, "requests", http)
        monkeypatch.setattr(ingest, "embed", lambda text: [0.0] * 768)
        ingest.create_collection(recreate=False)
        create = [body for url, body in http.puts if url.endswith("/process_knowledge")]
        assert create[0]["vectors"]["size"] == 768

    def test_payload_index_failure_is_not_silent(self, ingest, monkeypatch):
        http = _IngestHTTP(index_status=403)
        monkeypatch.setattr(ingest, "requests", http)
        monkeypatch.setattr(ingest, "embed", lambda text: [0.0] * 384)
        with pytest.raises(SystemExit) as exc:
            ingest.create_collection(recreate=False)
        assert "payload index" in str(exc.value)


# ---------------------------------------------------------------------------
# Backend error detail (2026-11-13 triage, row 12)
# ---------------------------------------------------------------------------


class TestBackendErrorDetailStaysInTheLog:
    """A backend failure answers the constant `backend_unavailable`.

    The exception text (the Qdrant host and port, the request path, sometimes a
    response body) used to be returned to the MCP caller as `message`. It now
    goes to the server log only.
    """

    @pytest.fixture
    def detail(self):
        return f"HTTPConnectionPool(host='10.20.30.40', port=6333): refused {secrets.token_hex(8)}"

    @pytest.fixture(autouse=True)
    def _no_audit_bus(self, server, monkeypatch):
        monkeypatch.setattr(server.Config, "AUDIT_BUS_URL", None, raising=False)

    @staticmethod
    def _failing(detail):
        def boom(*args, **kwargs):
            raise RuntimeError(detail)

        return boom

    def test_process_query_returns_no_exception_text(self, server, monkeypatch, caplog, detail):
        monkeypatch.setattr(server, "q_search", self._failing(detail))
        with caplog.at_level(logging.ERROR, logger="process-knowledge-mcp"):
            out = server.tool_process_query({"query": "anything"})
        assert out == {"error": "backend_unavailable"}
        assert detail in caplog.text  # the operator still gets the cause

    def test_process_lookup_returns_no_exception_text(self, server, monkeypatch, caplog, detail):
        monkeypatch.setattr(server, "q_lookup", self._failing(detail))
        with caplog.at_level(logging.ERROR, logger="process-knowledge-mcp"):
            out = server.tool_process_lookup({"id": "SEC-CIS-001"})
        assert out == {"error": "backend_unavailable"}
        assert detail in caplog.text


# ---------------------------------------------------------------------------
# Base image pin (2026-11-13 triage, row 14)
# ---------------------------------------------------------------------------


class TestDockerfileBaseImagePinned:
    """Every image the Dockerfile builds FROM names a digest, so a rebuild cannot
    pick up a different base because the tag moved."""

    def test_every_from_names_a_sha256_digest(self):
        lines = (REPO_ROOT / "Dockerfile").read_text().splitlines()
        images = [line.split()[1] for line in lines if line.upper().startswith("FROM ")]
        assert images, "no FROM line found"
        for image in images:
            assert re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", image), f"FROM {image} has no digest"


# ---------------------------------------------------------------------------
# No silent failures (Code Hardener scan of 46a08b8, ruff S110 at server.py:631, :780)
# ---------------------------------------------------------------------------


class TestFailuresAreNotSilent:
    BUS = "http://127.0.0.1:1/bus-path-with-a-name"

    def _lines(self, caplog):
        return [r.getMessage() for r in caplog.records if r.name == "process-knowledge-mcp"]

    def test_an_unreachable_audit_bus_is_logged_without_its_url(self, server, monkeypatch, caplog):
        monkeypatch.setattr(server.Config, "AUDIT_BUS_URL", self.BUS, raising=False)
        with caplog.at_level(logging.WARNING, logger="process-knowledge-mcp"):
            server.audit("process_query", {"query": "x"}, "ok")  # still must not raise
        assert self._lines(caplog) == ["audit event for process_query not sent: ConnectionError"]
        assert all("bus-path-with-a-name" not in r.getMessage() for r in caplog.records)

    def test_a_duplicate_check_that_cannot_run_is_reported(self, server, monkeypatch, caplog):
        monkeypatch.setattr(server.Config, "SCHEMA_PATH", EXAMPLES / "_schema.yaml")
        monkeypatch.setattr(server.Config, "AUDIT_BUS_URL", None, raising=False)

        def down(*a, **k):
            raise server.requests.ConnectionError(f"cannot reach {self.BUS}")

        monkeypatch.setattr(server, "q_search", down)
        candidate = {"id": "DEV-NEW-001", "knowledge_type": "rule", "name": "x", "condition": "y",
                     "action": "z", "domain": "development.testing", "source": "manual",
                     "effective_date": "2026-05-01", "status": "active"}
        with caplog.at_level(logging.WARNING, logger="process-knowledge-mcp"):
            out = server.tool_process_validate({"candidate": candidate, "target_domain": "development"})
        assert out["valid"] is True and out["errors"] == []
        assert [s["type"] for s in out["suggestions"]] == ["duplicate_check_unavailable"]
        assert self._lines(caplog) == ["duplicate check skipped: ConnectionError"]
        assert "bus-path-with-a-name" not in json.dumps(out)
