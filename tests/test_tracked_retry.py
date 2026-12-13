"""Exact retries of tracked overwrites replay their receipt.

``remember --overwrite --track-history`` guards against the revision it reads
just before writing. That read is an attempt-local concurrency check, so it
must not be part of retry identity: the first attempt advances the revision,
and an exact retry would otherwise look like a different request.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from grag import cli, cli_graph
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.config import GragConfig
from grag.core.mutations import request_digest
from grag.core.types import EvidenceUpdate, UpsertNode, UpsertNodesRequest

TRACKED = ("--overwrite", "--track-history", "--operation-id", "retry-example")


@pytest.fixture()
def graph(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    config = GragConfig(db_path=tmp_path / "memory.lbdb", buffer_pool_size=128 * 1024**2)

    def run(*args, success=True):
        status = cli.main(["--db", str(config.db_path), *args])
        output = capsys.readouterr()
        assert status == (0 if success else 1), output
        return json.loads(output.out) if success and "--json" in args else output

    return config, run


def _state(run, node="Memory:policy"):
    history = run("context", node, "--history", "--json")["history"]["entries"]
    return history, run("inspect", node, "--json")["node"]["text"]


def _conflict(run, *args):
    error = run(*args, success=False)
    assert "already used with a different request" in error.err, error.err


def test_immediate_retry_replays_original_receipt(graph):
    _, run = graph
    run("remember", "first", "--id", "policy", "--json")
    first = run("remember", "second", "--id", "policy", *TRACKED, "--json")
    assert first["revision"] and not first["replayed"]
    before = _state(run)
    again = run("remember", "second", "--id", "policy", *TRACKED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert again["history"] == first["history"]
    assert _state(run) == before == (before[0], "second")


def test_retry_after_later_edit_does_not_resurrect(graph):
    _, run = graph
    run("remember", "first", "--id", "policy")
    first = run("remember", "second", "--id", "policy", *TRACKED, "--json")
    run("remember", "third", "--id", "policy", "--expected-revision", first["revision"], "--track-history")
    before = _state(run)
    again = run("remember", "second", "--id", "policy", *TRACKED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert _state(run) == before and before[1] == "third"


def test_retry_after_reopen_replays(graph, tmp_path):
    """Each CLI call opens and closes the embedded database: a restart."""
    config, run = graph
    run("remember", "first", "--id", "policy")
    first = run("remember", "second", "--id", "policy", *TRACKED, "--json")
    # A brand-new process-equivalent: fresh config object, same file.
    fresh = GragConfig(db_path=config.db_path, buffer_pool_size=128 * 1024**2)
    assert fresh.db_path == config.db_path
    assert run("remember", "second", "--id", "policy", *TRACKED, "--json")["revision"] == first["revision"]


@pytest.mark.parametrize("change", [
    ("different", "--id", "policy", *TRACKED),
    ("second", "--id", "policy", "--source", "other.md", *TRACKED),
    ("second", "--id", "policy", "--label", "Note", *TRACKED),
    ("second", "--id", "other", *TRACKED),
    ("second", "--id", "policy", "--reason", "why", *TRACKED),
    ("second", "--id", "policy", "--overwrite", "--operation-id", "retry-example"),
    ("second", "--id", "policy", "--create-only", "--operation-id", "retry-example"),
    ("second", "--id", "policy", "--track-history", "--operation-id", "retry-example"),
])
def test_same_operation_id_with_altered_request_conflicts(graph, change):
    _, run = graph
    run("remember", "first", "--id", "policy")
    run("remember", "second", "--id", "policy", *TRACKED)
    before = _state(run)
    _conflict(run, "remember", *change)
    assert _state(run) == before


def test_explicit_guard_stays_in_identity(graph):
    _, run = graph
    saved = run("remember", "v1", "--id", "policy", "--track-history", "--json")
    args = ("remember", "v2", "--id", "policy", "--expected-revision", saved["revision"],
            "--track-history", "--operation-id", "guarded")
    first = run(*args, "--json")
    # The explicit revision is now stale, yet the exact request replays.
    assert run(*args, "--json")["revision"] == first["revision"]
    # Same ID with a different explicit guard is a different request.
    _conflict(run, "remember", "v2", "--id", "policy", "--expected-revision", first["revision"],
              "--track-history", "--operation-id", "guarded")
    # And the tracked-overwrite mode differs from an explicit guard.
    _conflict(run, "remember", "v2", "--id", "policy", "--overwrite", "--track-history",
              "--operation-id", "guarded")
    # A stale explicit guard with a new ID still conflicts.
    stale = run("remember", "v3", "--id", "policy", "--expected-revision", saved["revision"],
                "--track-history", "--operation-id", "guarded-2", success=False)
    assert "conflict" in stale.err.lower()


def test_reason_without_track_history_replays(graph):
    _, run = graph
    run("remember", "first", "--id", "policy")
    args = ("remember", "second", "--id", "policy", "--overwrite", "--reason", "fix", "--operation-id", "r1")
    first = run(*args, "--json")
    assert first["history"] == {"Memory:policy": "recorded"}
    before = _state(run)
    assert run(*args, "--json")["replayed"]
    assert _state(run) == before


def test_initially_missing_row_replays(graph):
    _, run = graph
    first = run("remember", "new", "--id", "policy", *TRACKED, "--json")
    assert first["history"] == {"Memory:policy": "created"}
    before = _state(run)
    again = run("remember", "new", "--id", "policy", *TRACKED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert _state(run) == before


def test_competing_writer_between_read_and_write_conflicts_without_receipt(graph, monkeypatch):
    """Writer A reads, writer B commits, A's observed guard must stop A."""
    _, run = graph
    run("remember", "first", "--id", "policy", "--track-history")
    real = cli_graph._current_revision

    def read_then_lose_race(client, label, key):
        seen = real(client, label, key)
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label=label, key=key, properties={"text": "writer B"}, expected_revision=seen,
            evidence=EvidenceUpdate(reason="B"))]))
        return seen

    monkeypatch.setattr(cli_graph, "_current_revision", read_then_lose_race)
    error = run("remember", "writer A", "--id", "policy", *TRACKED, success=False)
    assert "conflict" in error.err.lower() and "different request" not in error.err
    monkeypatch.setattr(cli_graph, "_current_revision", real)
    history, text = _state(run)
    assert text == "writer B"
    # No receipt was stored: the same command now applies on the new base.
    won = run("remember", "writer A", "--id", "policy", *TRACKED, "--json")
    assert not won["replayed"] and _state(run)[1] == "writer A"
    assert len(_state(run)[0]) == len(history) + 1


def test_plain_and_legacy_digests_are_unchanged():
    """Existing receipts (including pre-observed-guard ones) keep replaying."""
    plain = UpsertNodesRequest(nodes=[UpsertNode(label="Memory", key="policy", properties={"text": "second"})],
                               operation_id="x")
    tracked = UpsertNodesRequest(nodes=[UpsertNode(
        label="Memory", key="policy", properties={"text": "second"}, expected_revision="absent",
        evidence=EvidenceUpdate(reason="r"))], operation_id="x")
    # Pinned from PR 20 (d5a932b2) before this change.
    assert request_digest(plain) == "8b745e72f2b03334028ef49a975fa0614b391222f49f15d03e40921867f113b7"
    assert request_digest(tracked) == "ba9ca5f1b4f65fb7d8e982128b20929bd9858962f24f167d598997300c90ca54"


def test_observed_guard_identity_ignores_value_but_not_presence():
    def req(observed=None, expected=None):
        return UpsertNodesRequest(nodes=[UpsertNode(
            label="Memory", key="policy", properties={"text": "x"}, observed_revision=observed,
            expected_revision=expected, evidence=EvidenceUpdate())], operation_id="x")
    a, b = "a" * 64, "b" * 64
    assert request_digest(req(observed=a)) == request_digest(req(observed=b)) == request_digest(req(observed="absent"))
    assert request_digest(req(observed=a)) != request_digest(req(expected=a))
    assert request_digest(req(observed=a)) != request_digest(req())
    with pytest.raises(ValueError):
        req(observed=a, expected=b)


def test_observed_guard_is_not_in_tool_schema():
    assert "observed_revision" not in json.dumps(UpsertNode.model_json_schema())
    assert "observed_revision" not in json.dumps(UpsertNodesRequest.model_json_schema())


def _borrow(monkeypatch, http, version="0.9.0"):
    monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, version, True, None))

    class Borrowed:
        def request(self, *args, **kwargs):
            return http.request(*args, **kwargs)

        def close(self):
            pass

    monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: Borrowed())
    monkeypatch.setattr("grag.service.GragService", lambda *a: pytest.fail("CLI attempted a second writer"))


def test_owner_backed_retry_replays(graph, monkeypatch):
    config, run = graph
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        run("remember", "first", "--id", "policy")
        first = run("remember", "second", "--id", "policy", *TRACKED, "--json")
        before = _state(run)
        again = run("remember", "second", "--id", "policy", *TRACKED, "--json")
        assert again["replayed"] and again["revision"] == first["revision"]
        assert _state(run) == before
        _conflict(run, "remember", "different", "--id", "policy", *TRACKED)
        # Plain writes through the owner do not carry the internal field.
        plain = run("remember", "plain", "--id", "other", "--json")
        assert plain["history"] == {"Memory:other": "created"}


def test_owner_without_capability_refuses_before_writing(graph, monkeypatch):
    config, run = graph
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        run("remember", "first", "--id", "policy")
        original = http.request

        def old_owner(method, url, **kw):
            response = original(method, url, **kw)
            if url.endswith("/api/health"):
                body = response.json()
                body["capabilities"].pop("observed_guard", None)
                from httpx import Response
                return Response(response.status_code, json=body, request=response.request)
            return response

        monkeypatch.setattr(http, "request", old_owner)
        error = run("remember", "second", "--id", "policy", *TRACKED, success=False)
        assert "does not support retry-safe tracked overwrites" in error.err
        assert _state(run)[1] == "first"
