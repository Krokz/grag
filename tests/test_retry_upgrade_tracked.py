"""Tracked-overwrite retries across an upgrade (PR 20 receipts), with create-only provenance.

PR 20 also sent the CLI default source explicitly, so these retries exercise
both legacy encodings together.

Receipts written by earlier versions carry an unprefixed digest. PR 20 clients
encoded a tracked overwrite's observed revision as expected_revision; such a
receipt replays for today's observed-guard retry only when its own history
shows that revision immediately before the write. Everything else conflicts
with a reconciliation hint, and nothing is written or rewritten.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from grag import cli
from grag.api.main import create_app
from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.mutations import (
    OPERATIONS_TABLE,
    apply_mutation,
    request_digest,
)
from grag.core.types import EvidenceUpdate, UpsertNode, UpsertNodesRequest
from test_tracked_retry import _borrow

OP = ("--operation-id", "attempt")
OBSERVED = ("--overwrite", "--track-history", *OP)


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
            # A refusal never prints a success payload.
            assert output.out.strip() == "", output.out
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


def _state(run, node="Memory:item"):
    return (run("context", node, "--history", "--json")["history"]["entries"],
            run("inspect", node, "--json")["node"])


def _pr20_tracked(run, text="second", *extra):
    """The request a PR 20 client sent for ``--overwrite --track-history``."""
    current = run("inspect", "Memory:item", "--json")["node"]["_revision"]
    first = run("remember", text, "--id", "item", "--source", "grag remember", "--expected-revision", current,
                "--track-history", *extra, *OP, "--json")
    return first


def _conflict(run, *args):
    error = run(*args, success=False)
    assert "already used with a different request" in error.err, error.err
    assert "grag inspect" in error.err and "new operation_id" in error.err
    return error


def test_pinned_vectors_from_released_and_branch_clients():
    """Digests recorded by real checkouts (tools/receipt_vectors.py) stay controls."""
    def req(**node):
        return UpsertNodesRequest(nodes=[UpsertNode(label="Memory", key="item", properties={"text": "second"},
                                                    **node)], operation_id="attempt")
    # main 6453e75c, PR 19 38004e72, PR 20 d5a932b2: plain create/update.
    assert request_digest(req(source="grag remember")) == \
        "83d4da24d8b5e9d403ab6b18dc3995fbd6afb208ffc2348644348410a8de2bb8"
    assert request_digest(req(source="design.md")) == \
        "b394e97ac91fb85c9602eb8cb1176744b665f4394212467a9c17c4e5b87b3a40"
    # PR 20 tracked overwrite of a missing record (observed "absent" sent as expected).
    pr20_new = req(source="grag remember", expected_revision="absent", evidence=EvidenceUpdate(reason=None))
    assert request_digest(pr20_new) == "250fe1888a5a68c6745fa61e7f1f6e0a70ecd765c50f8b5868a4b5a487555161"
    # 3c67bd4 observed-guard encoding (value excluded, presence kept).
    observed = req(source="grag remember", observed_revision="a" * 64, evidence=EvidenceUpdate(reason=None))
    assert request_digest(observed) == "1a29b79b6d295327cb10e8f72f9fa62725b9967c71a4a5626e30d86c61738ddb"


def test_pr20_tracked_receipt_replays_for_observed_retry(graph):
    config, run = graph
    run("remember", "first", "--id", "item")
    first = _pr20_tracked(run)
    _as_legacy(config)
    before = _state(run)
    again = run("remember", "second", "--id", "item", *OBSERVED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert _state(run) == before
    # The stored receipt is not rewritten.
    engine = _engine(config)
    try:
        stored = engine.execute(f"MATCH (o:{OPERATIONS_TABLE}) RETURN o.digest").rows[0][0]
    finally:
        engine.close()
    assert ":" not in stored


def test_pr20_tracked_create_replays(graph):
    config, run = graph
    run("remember", "second", "--id", "item", "--source", "grag remember", "--expected-revision", "absent",
        "--track-history", *OP)
    _as_legacy(config)
    again = run("remember", "second", "--id", "item", *OBSERVED, "--json")
    assert again["replayed"] and again["history"] == {"Memory:item": "created"}


def test_legacy_replay_after_later_edits_and_reopen(graph):
    config, run = graph
    run("remember", "first", "--id", "item")
    first = _pr20_tracked(run)
    _as_legacy(config)
    run("remember", "third", "--id", "item", "--expected-revision", first["revision"], "--track-history")
    run("remember", "fourth", "--id", "item", *OBSERVED[:2], "--operation-id", "later")
    before = _state(run)
    again = run("remember", "second", "--id", "item", *OBSERVED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert _state(run) == before and before[1]["text"] == "fourth"


@pytest.mark.parametrize("change", [
    ("different", "--id", "item", *OBSERVED),
    ("second", "--id", "other", *OBSERVED),
    ("second", "--id", "item", "--label", "Note", *OBSERVED),
    ("second", "--id", "item", "--reason", "why", *OBSERVED),
    ("second", "--id", "item", "--source", "other.md", *OBSERVED),
    ("second", "--id", "item", "--overwrite", *OP),
    ("second", "--id", "item", "--track-history", *OP),
    ("second", "--id", "item", "--create-only", *OP),
])
def test_legacy_receipt_with_altered_request_conflicts(graph, change):
    config, run = graph
    run("remember", "first", "--id", "item")
    _pr20_tracked(run)
    _as_legacy(config)
    before = _state(run)
    _conflict(run, "remember", *change)
    assert _state(run) == before


def test_explicit_guard_retry_keeps_its_value(graph):
    """An explicit guard stays in identity: a different value conflicts even on a legacy receipt."""
    config, run = graph
    saved = run("remember", "first", "--id", "item", "--track-history", "--json")
    first = _pr20_tracked(run)
    _as_legacy(config)
    _conflict(run, "remember", "second", "--id", "item", "--source", "grag remember", "--expected-revision",
              first["revision"], "--track-history", *OP)
    assert run("remember", "second", "--id", "item", "--source", "grag remember", "--expected-revision",
               saved["revision"], "--track-history", *OP, "--json")["replayed"]


def test_marked_receipt_never_matches_a_legacy_encoding(graph):
    """Receipts written by this version keep explicit and observed guards apart."""
    _, run = graph
    run("remember", "first", "--id", "item", "--track-history")
    _pr20_tracked(run)
    _conflict(run, "remember", "second", "--id", "item", *OBSERVED)


def test_missing_history_fails_closed(graph):
    """Without the durable entry that proves the earlier revision, refuse."""
    config, run = graph
    run("remember", "first", "--id", "item")
    _pr20_tracked(run)
    _as_legacy(config)
    engine = _engine(config)
    try:
        engine.execute_write("MATCH (h:_grag_evidence_history) WHERE h.sequence = 0 DELETE h")
    finally:
        engine.close()
    _conflict(run, "remember", "second", "--id", "item", *OBSERVED)


def test_concurrent_legacy_retries_replay_once(graph):
    config, run = graph
    run("remember", "first", "--id", "item")
    first = _pr20_tracked(run)
    _as_legacy(config)
    entries = len(_state(run)[0])
    engine = _engine(config)
    results, errors = [], []

    def retry():
        try:
            results.append(apply_mutation(engine, config, UpsertNodesRequest(nodes=[UpsertNode(
                label="Memory", key="item", properties={"text": "second"}, source="grag remember",
                observed_revision="b" * 64, evidence=EvidenceUpdate(reason=None))], operation_id="attempt")))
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
    assert all(r.replayed and r.revisions == {"Memory:item": first["revision"]} for r in results)
    assert len(_state(run)[0]) == entries


def test_legacy_client_against_new_owner_then_new_client_retry(graph, monkeypatch):
    """Mixed versions: a PR 20 shaped request through today's owner, then an observed retry."""
    config, run = graph
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        run("remember", "first", "--id", "item")
        first = _pr20_tracked(run)
    _as_legacy(config)
    with TestClient(create_app(config)) as http:
        _borrow(monkeypatch, http)
        again = run("remember", "second", "--id", "item", *OBSERVED, "--json")
        assert again["replayed"] and again["revision"] == first["revision"]
        assert any("earlier grag" in w for w in again["warnings"])


def test_receipt_from_observed_guard_lineage_replays_without_source(graph):
    """A 3c67bd4-lineage receipt ("g:" flag, explicit default source) after this upgrade."""
    config, run = graph
    run("remember", "first", "--id", "item")
    prior = run("inspect", "Memory:item", "--json")["node"]["_revision"]
    first = run("remember", "second", "--id", "item", "--source", "grag remember", *OBSERVED, "--json")
    engine = _engine(config)
    try:
        stored = engine.execute(f"MATCH (o:{OPERATIONS_TABLE}) RETURN o.digest").rows[0][0]
        engine.execute_write(f"MATCH (o:{OPERATIONS_TABLE}) SET o.digest=$d", {"d": "g:" + stored.partition(":")[2]})
    finally:
        engine.close()
    again = run("remember", "second", "--id", "item", *OBSERVED, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    # The guard flag still holds: the explicit guard equal to the observed one
    # does not match that receipt.
    _conflict(run, "remember", "second", "--id", "item", "--source", "grag remember",
              "--expected-revision", prior, "--track-history", *OP)
