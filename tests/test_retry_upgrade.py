"""Retries that cross a grag upgrade replay only when the receipt proves equivalence.

Before create_source, clients resolved the default "grag remember" provenance
themselves: main and PR 20 always sent it explicitly, PR 19 only when its
pre-check found no record. A receipt from those versions (unprefixed digest)
replays for today's request only when its stored outcome shows both encodings
wrote the same values. Otherwise the retry conflicts, says why, and points at
reconciliation; nothing is written or rewritten.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from grag import cli
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.mutations import (
    OPERATIONS_TABLE,
    apply_mutation,
    request_digest,
)
from grag.core.types import EvidenceUpdate, UpsertNode, UpsertNodesRequest

OP = ("--operation-id", "attempt")


def _borrow(monkeypatch, http, version="0.9.0"):
    monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, version, True, None))

    class Borrowed:
        def request(self, *args, **kwargs):
            return http.request(*args, **kwargs)

        def close(self):
            pass

    monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: Borrowed())
    monkeypatch.setattr("grag.service.GragService", lambda *a: pytest.fail("CLI attempted a second writer"))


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
        if not success:
            assert output.out.strip() == "", output.out  # a refusal never prints success
            return output
        return json.loads(output.out) if "--json" in args else output

    return config, run


def _engine(config):
    return Engine(GragConfig(db_path=config.db_path, buffer_pool_size=128 * 1024**2))


def _as_legacy(config, op="attempt"):
    """Strip the encoding flags, as an earlier grag stored the same digest."""
    engine = _engine(config)
    try:
        stored = engine.execute(f"MATCH (o:{OPERATIONS_TABLE} {{id:$id}}) RETURN o.digest", {"id": op}).rows[0][0]
        assert stored.startswith("cg:")
        engine.execute_write(f"MATCH (o:{OPERATIONS_TABLE} {{id:$id}}) SET o.digest=$d",
                             {"id": op, "d": stored.partition(":")[2]})
    finally:
        engine.close()


def _legacy_write(config, text="second", **node):
    """Send a request shape the CLI no longer builds (e.g. PR 19's omitted source)."""
    engine = _engine(config)
    try:
        apply_mutation(engine, config, UpsertNodesRequest(nodes=[UpsertNode(
            label="Memory", key="item", properties={"text": text}, **node)], operation_id="attempt"))
    finally:
        engine.close()
    _as_legacy(config)


def _node(run):
    return run("inspect", "Memory:item", "--json")["node"]


def _conflict(run, *args, reason=None):
    error = run(*args, success=False)
    assert "already used with a different request" in error.err, error.err
    assert "grag inspect" in error.err and "new operation_id" in error.err
    if reason:
        assert reason in error.err, error.err
    return error


RETRY = ("remember", "second", "--id", "item", *OP, "--json")


def test_pinned_vectors_from_released_and_branch_clients():
    """Digests recorded by real checkouts (tools/receipt_vectors.py) stay controls."""
    def req(**node):
        return UpsertNodesRequest(nodes=[UpsertNode(label="Memory", key="item", properties={"text": "second"},
                                                    **node)], operation_id="attempt")
    # main 6453e75c / PR 20 d5a932b2 (create and update) and PR 19 38004e72 (create).
    assert request_digest(req(source="grag remember")) == \
        "83d4da24d8b5e9d403ab6b18dc3995fbd6afb208ffc2348644348410a8de2bb8"
    # PR 19 update of an existing record without --source.
    assert request_digest(req()) == "b262871eb0129a456c1ec15b03e126cb0d6db5074ddea94ada4e09152e73b40b"
    # dcb3e6c create-only provenance, and an explicit source on every version.
    assert request_digest(req(create_source="grag remember")) == \
        "3e1117a25920e565b95c3262c9ea822f98975ac78cdc302641a1124ef6fc2d1c"
    assert request_digest(req(source="design.md")) == \
        "b394e97ac91fb85c9602eb8cb1176744b665f4394212467a9c17c4e5b87b3a40"


def test_explicit_default_on_create_replays(graph):
    """main, PR 20 and PR 19 creates sent source='grag remember'."""
    config, run = graph
    run("remember", "seed", "--id", "seed")
    first = run("remember", "second", "--id", "item", "--source", "grag remember", *OP, "--json")
    _as_legacy(config)
    before = _node(run)
    again = run(*RETRY)
    assert again["replayed"] and again["revision"] == first["revision"]
    assert any("earlier grag" in w for w in again["warnings"])
    assert _node(run) == before and before["_source"] == "grag remember"


def test_pr19_update_without_source_replays(graph):
    config, run = graph
    run("remember", "first", "--id", "item", "--source", "design.md")
    _legacy_write(config)
    before = _node(run)
    assert run(*RETRY)["replayed"]
    assert _node(run) == before and before["_source"] == "design.md"


def test_explicit_default_on_untracked_update_fails_closed(graph):
    """main/PR 20 reset the source on update; the previous one is not recorded."""
    config, run = graph
    run("remember", "first", "--id", "item")
    run("remember", "second", "--id", "item", "--source", "grag remember", *OP)
    _as_legacy(config)
    before = _node(run)
    _conflict(run, *RETRY, reason="previous source is not recorded")
    assert _node(run) == before


@pytest.mark.parametrize(("prior", "replays"), [("grag remember", True), ("design.md", False)])
def test_explicit_default_on_tracked_update_uses_history(graph, prior, replays):
    config, run = graph
    saved = run("remember", "first", "--id", "item", "--source", prior, "--track-history", "--json")
    run("remember", "second", "--id", "item", "--source", "grag remember", "--expected-revision",
        saved["revision"], "--track-history", *OP)
    _as_legacy(config)
    args = ("remember", "second", "--id", "item", "--expected-revision", saved["revision"],
            "--track-history", *OP, "--json")
    if replays:
        assert run(*args)["replayed"]
    else:
        _conflict(run, *args, reason="leave that source unchanged")


def test_create_without_source_by_api_fails_closed(graph):
    """An older API caller created the record with no source; this retry would set one."""
    config, run = graph
    run("remember", "seed", "--id", "seed")
    _legacy_write(config)
    _conflict(run, *RETRY, reason="created the node without a source")
    assert _node(run).get("_source") is None


def test_marked_receipt_never_matches_a_legacy_encoding(graph):
    _, run = graph
    run("remember", "seed", "--id", "seed")
    run("remember", "second", "--id", "item", "--source", "grag remember", *OP)
    _conflict(run, *RETRY)


@pytest.mark.parametrize("change", [
    ("different", "--id", "item", *OP),
    ("second", "--id", "other", *OP),
    ("second", "--id", "item", "--label", "Note", *OP),
    ("second", "--id", "item", "--reason", "why", *OP),
    ("second", "--id", "item", "--source", "other.md", *OP),
    ("second", "--id", "item", "--expected-revision", "absent", *OP),
    ("second", "--id", "item", "--track-history", *OP),
])
def test_legacy_receipt_with_altered_request_conflicts(graph, change):
    config, run = graph
    run("remember", "seed", "--id", "seed")
    run("remember", "second", "--id", "item", "--source", "grag remember", *OP)
    _as_legacy(config)
    before = _node(run)
    _conflict(run, "remember", *change)
    assert _node(run) == before


def test_legacy_replay_after_later_edit_and_reopen(graph):
    config, run = graph
    run("remember", "seed", "--id", "seed")
    first = run("remember", "second", "--id", "item", "--source", "grag remember", *OP, "--json")
    _as_legacy(config)
    run("remember", "third", "--id", "item", "--source", "notes.md")
    before = _node(run)
    again = run(*RETRY)
    assert again["replayed"] and again["revision"] == first["revision"]
    assert _node(run) == before and before["text"] == "third"


def test_concurrent_legacy_retries_replay_once(graph):
    config, run = graph
    run("remember", "seed", "--id", "seed")
    first = run("remember", "second", "--id", "item", "--source", "grag remember", *OP, "--json")
    _as_legacy(config)
    engine = _engine(config)
    results, errors = [], []

    def retry():
        try:
            results.append(apply_mutation(engine, config, UpsertNodesRequest(nodes=[UpsertNode(
                label="Memory", key="item", properties={"text": "second"}, create_source="grag remember")],
                operation_id="attempt")))
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    try:
        threads = [threading.Thread(target=retry) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        engine.close()
    assert not errors and len(results) == 4
    assert all(r.replayed and r.revisions == first.get("revisions", r.revisions) for r in results)
    assert {r.revisions["Memory:item"] for r in results} == {first["revision"]}


def test_owner_without_create_source_refuses_before_writing(graph, monkeypatch):
    """Dropping create_source would change the write; an older owner is refused."""
    config, run = graph
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        run("remember", "seed", "--id", "seed")
        original = http.request

        def old_owner(method, url, **kw):
            response = original(method, url, **kw)
            if url.endswith("/api/health"):
                body = response.json()
                body["capabilities"].pop("create_source", None)
                return Response(response.status_code, json=body, request=response.request)
            return response

        monkeypatch.setattr(http, "request", old_owner)
        error = run("remember", "second", "--id", "item", *OP, success=False)
        assert "does not support create-only provenance" in error.err
        # An explicit source needs no new capability.
        assert not run("remember", "second", "--id", "item", "--source", "x.md", "--json")["replayed"]


def test_legacy_shape_through_new_owner_then_new_client_retry(graph, monkeypatch):
    config, run = graph
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        run("remember", "first", "--id", "item")
        response = http.request("POST", "/api/nodes/upsert", json={"operation_id": "attempt", "nodes": [
            {"label": "Memory", "key": "item", "properties": {"text": "second"}, "source": None}]})
        assert response.status_code == 200, response.text
    _as_legacy(config)
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        assert run(*RETRY)["replayed"]


def test_tracked_reason_is_preserved_in_identity():
    base = {"label": "Memory", "key": "item", "properties": {"text": "x"}, "expected_revision": "absent"}
    a = UpsertNodesRequest(nodes=[UpsertNode(**base, evidence=EvidenceUpdate(reason="a"))], operation_id="o")
    b = UpsertNodesRequest(nodes=[UpsertNode(**base, evidence=EvidenceUpdate(reason="b"))], operation_id="o")
    assert request_digest(a) != request_digest(b)
