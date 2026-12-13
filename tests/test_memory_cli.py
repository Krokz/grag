"""M20: CLI conveniences retain the existing memory, revision and owner contracts."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from grag import cli
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.cli_graph import _anchor_notice
from grag.client import GraphClient
from grag.config import GragConfig, database_identity
from grag.core.types import DefineSchemaRequest, QueryRequest, UpsertNodesRequest
from grag.service import GragService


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


def test_save_inspect_revise_retire_and_history_loop(graph):
    config, run = graph
    saved = run("remember", "Retry twice", "--id", "retry", "--track-history", "--source", "design.md", "--json")
    assert saved["revision"] == saved["revisions"]["Memory:retry"]
    inspected = run("inspect", "Memory:retry", "--json")
    assert inspected["revision"] == saved["revision"]
    assert inspected["node"]["text"] == "Retry twice" and inspected["node"]["_source"] == "design.md"
    assert inspected["database"] == str(config.db_path) and inspected["evidence_policy"] == "all"
    assert "_ID" not in inspected["node"]
    args = ("remember", "Retry three times", "--id", "retry", "--reason", "Revised acceptance", "--source", "review.md",
            "--expected-revision", inspected["revision"], "--operation-id", "revise-1", "--json")
    revised = run(*args)
    assert revised["revision"] != inspected["revision"]
    assert run(*args)["replayed"]
    error = run("remember", "stale update", "--id", "retry", "--expected-revision", saved["revision"], success=False)
    assert "conflict" in error.err.lower()
    retired = run("retire", "Memory:retry", "--expected-revision", revised["revision"], "--reason", "No longer applies", "--json")
    assert retired["revision"] != revised["revision"]
    current = run("context", "Memory:retry", "--json")
    assert not current["included_node_ids"] and current["excluded_evidence"] == 1
    assert not run("search", "Retry", "--json")["included_node_ids"]
    all_evidence = run("search", "Retry", "--evidence", "all", "--json")
    assert "Memory:retry" in all_evidence["included_node_ids"] and 'retracted' in all_evidence["context"]
    latest = run("inspect", "Memory:retry", "--json")
    assert latest["node"]["text"] == "Retry three times" and latest["node"]["_source"] == "review.md"
    assert latest["node"]["_evidence_state"] == "retracted"
    history = run("context", "Memory:retry", "--history", "--json")["history"]
    assert [e["sequence"] for e in history["entries"]] == [3, 2, 1]
    assert history["entries"][0]["reason"] == "No longer applies"
    assert history["entries"][1]["source"] == "review.md"
    assert history["entries"][0]["actor"] is None  # CLI does not invent an authenticated user
    previous = run("context", "Memory:retry", "--revision", "1", "--json")
    assert "Retry twice" in previous["context"]
    assert run("context", "Memory:retry", "--history", "--history-before", "2", "--json")["history"]["entries"][0]["sequence"] == 1
    # The same retry receipt does not resurrect a later-retired memory.
    assert run(*args)["replayed"]
    assert run("inspect", "Memory:retry", "--json")["revision"] == retired["revision"]


def test_existing_unguarded_remember_remains_compatible_and_history_adopts_baseline(graph):
    _, run = graph
    run("remember", "old", "--id", "legacy")
    run("remember", "latest", "--id", "legacy")
    before = run("inspect", "Memory:legacy", "--json")
    assert before["node"]["text"] == "latest"
    failed = run("remember", "accidental overwrite", "--id", "legacy", "--track-history", success=False)
    assert "conflict" in failed.err.lower()
    run("remember", "corrected", "--id", "legacy", "--track-history", "--expected-revision", before["revision"])
    history = run("context", "Memory:legacy", "--history", "--json")["history"]
    assert [e["sequence"] for e in history["entries"]] == [1, 0]
    assert history["entries"][1]["baseline"]
    assert "latest" in run("context", "Memory:legacy", "--revision", "0", "--json")["context"]


@pytest.mark.parametrize("key", ["with:colon", 'with"quote', "with'quote", "with\\slash", "line\nfeed",
                                 'x" RETURN n UNION MATCH (n) RETURN n //', "שלום 🌍"])
def test_inspect_literal_is_safe_and_exact(graph, key):
    _, run = graph
    run("remember", "selected", "--id", key)
    run("remember", "unrelated", "--id", "other")
    result = run("inspect", f"Memory:{key}", "--json")
    assert result["node_id"] == f"Memory:{key}" and result["node"]["text"] == "selected"


def test_inspect_and_retire_support_custom_primary_keys_and_preserve_links(graph):
    config, run = graph
    with closing(GragService(config)) as service:
        service.define_schema(DefineSchemaRequest.model_validate({
            "node_tables": [
                {"name": "Decision", "primary_key": "name", "properties": [{"name": "summary"}]},
                {"name": "Ticket", "primary_key": "number", "properties": [{"name": "number", "type": "INT64"}]},
            ], "rel_tables": [{"name": "INFORMS", "from_label": "Decision", "to_label": "Ticket"}],
        }))
        service.upsert_nodes(UpsertNodesRequest.model_validate({"nodes": [
            {"label": "Decision", "key": "retry", "properties": {"summary": "Retry three times"}, "source": "design.md"},
            {"label": "Ticket", "key": 42},
        ], "edges": [{"type": "INFORMS", "from_label": "Decision", "from_key": "retry", "to_label": "Ticket", "to_key": 42}]}))
    ticket = run("inspect", "Ticket:0042", "--json")
    assert ticket["node_id"] == "Ticket:42"
    run("retire", "Ticket:42", "--expected-revision", ticket["revision"])
    decision = run("inspect", "Decision:retry", "--json")
    run("retire", "Decision:retry", "--expected-revision", decision["revision"])
    with closing(GragService(config)) as service:
        assert service.cypher_query(QueryRequest(cypher="MATCH (d:Decision)-[:INFORMS]->(t:Ticket) RETURN d.summary,t.number")).rows == [["Retry three times", 42]]


@pytest.mark.parametrize("args", [
    ("remember", "test", "--operation-id", "retry-without-id"),
    ("retire", "Memory:missing", "--expected-revision", "absent"),
    ("inspect", "not-canonical"),
    ("inspect", "Memory:"),
    ("inspect", 'Memory) RETURN n //:x'),
    ("inspect", "Missing:x"),
])
def test_invalid_or_unknown_targets_fail_without_creating_memory(graph, args):
    config, run = graph
    run(*args, success=False)
    with closing(GragService(config)) as service:
        assert not service.describe_schema().node_tables


def test_retire_cannot_create_missing_node_or_overwrite_a_newer_edit(graph):
    _, run = graph
    run("remember", "exists", "--id", "other")
    error = run("retire", "Memory:missing", "--expected-revision", "0" * 64, success=False)
    assert "conflict" in error.err.lower()
    before = run("inspect", "Memory:other", "--json")
    run("remember", "newer", "--id", "other")
    run("retire", "Memory:other", "--expected-revision", before["revision"], success=False)
    assert run("context", "Memory:other", "--json")["included_node_ids"] == ["Memory:other"]


def test_retirement_clears_supersession_without_altering_replacement(graph):
    config, run = graph
    run("remember", "previous rule", "--id", "previous")
    run("remember", "current rule", "--id", "current")
    old = run("inspect", "Memory:previous", "--json")
    replacement = run("inspect", "Memory:current", "--json")
    with closing(GragService(config)) as service:
        service.upsert_nodes(UpsertNodesRequest.model_validate({"nodes": [{
            "label": "Memory", "key": "previous", "expected_revision": old["revision"],
            "evidence": {"state": "superseded", "superseded_by": "Memory:current"},
        }]}))
    old = run("inspect", "Memory:previous", "--json")
    run("retire", "Memory:previous", "--expected-revision", old["revision"])
    retired = run("inspect", "Memory:previous", "--json")
    assert retired["node"]["_evidence_state"] == "retracted" and not retired["node"].get("_superseded_by")
    assert run("inspect", "Memory:current", "--json")["revision"] == replacement["revision"]


def test_history_human_output_includes_entries_and_continuation(graph):
    _, run = graph
    saved = run("remember", "tracked", "--id", "one", "--track-history", "--reason", "initial", "--json")
    run("remember", "two", "--id", "one", "--reason", "correction", "--expected-revision", saved["revision"])
    output = run("context", "Memory:one", "--history")
    assert '"history"' in output.out and "correction" in output.out and "next_before" in output.out
    run("context", "Memory:one", "--history-before", "1", success=False)
    run("context", "Memory:one", "Memory:other", "--history", success=False)


def test_new_memory_commands_use_existing_owner(graph, monkeypatch):
    config, run = graph
    with TestClient(create_app(config)) as http:
        monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, "0.9.0", True, None))

        class Borrowed:
            def request(self, *args, **kwargs):
                return http.request(*args, **kwargs)

            def close(self):
                pass

        monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: Borrowed())
        monkeypatch.setattr("grag.service.GragService", lambda *a: pytest.fail("CLI attempted a second writer"))
        run("remember", "shared", "--id", "shared", "--track-history")
        before = run("inspect", "Memory:shared", "--json")
        # Direct owner setup marks a reviewed memory with an expiry. A CLI
        # patch through HTTP must preserve those omitted fields.
        service = http.app.state.service
        service.upsert_nodes(UpsertNodesRequest.model_validate({"nodes": [{
            "label": "Memory", "key": "shared", "expected_revision": before["revision"],
            "evidence": {"review": "accepted", "expires_at": "2099-01-01T00:00:00+00:00"},
        }]}))
        before = run("inspect", "Memory:shared", "--json")
        retired = run("retire", "Memory:shared", "--expected-revision", before["revision"], "--operation-id", "retire-shared", "--json")
        replay = run("retire", "Memory:shared", "--expected-revision", before["revision"], "--operation-id", "retire-shared")
        assert "Replayed the earlier operation" in replay.out
        assert run("inspect", "Memory:shared", "--json")["revision"] == retired["revision"]
        node = run("inspect", "Memory:shared", "--json")["node"]
        assert node["_review_state"] == "accepted" and node["_expires_at"].startswith("2099-01-01")
        assert len(run("context", "Memory:shared", "--history", "--json")["history"]["entries"]) == 3
        # The generic typed client must still transmit explicit nulls, while
        # leaving omitted evidence fields alone. Empty patches enable history.
        with GraphClient(config) as client:
            result = client.call("upsert_nodes", UpsertNodesRequest.model_validate({"nodes": [{
                "label": "Memory", "key": "shared", "expected_revision": retired["revision"],
                "evidence": {"expires_at": None},
            }]}))
            client.call("upsert_nodes", UpsertNodesRequest.model_validate({"nodes": [{
                "label": "Memory", "key": "shared", "expected_revision": result["revisions"]["Memory:shared"],
                "evidence": {},
            }]}))
        node = run("inspect", "Memory:shared", "--json")["node"]
        assert "_expires_at" not in node and node["_review_state"] == "accepted"
        assert node["_evidence_state"] == "retracted"


def test_remember_anchors_checkout_relative_sources_and_spares_older_owners(graph, monkeypatch):
    config, run = graph  # the fixture's cwd is the checkout
    (config.db_path.parent / "svc").mkdir()
    (config.db_path.parent / "svc" / "usage.py").write_text("logical = uncached + cache_read\n")
    run("memory", "adopt")
    run("remember", "Logical input includes cache reads.", "--label", "Decision", "--id", "usage",
        "--source", "discussion; svc/usage.py:1", "--track-history")
    (config.db_path.parent / "svc" / "usage.py").write_text("logical = uncached\n")
    assert run("context", "Decision:usage", "--json")["subgraph"]["nodes"][0]["properties"]["_source_changed"] == ["svc/usage.py"]

    sent = []

    identity = database_identity(config.db_path)

    class OldOwner:  # predates anchor_roots and rejects unknown request fields
        def request(self, method, path, **kwargs):
            sent.append(kwargs.get("json"))
            body = ({"status": "ok", "server_id": identity, "capabilities": {"memory_preset": 1}}
                    if path == "/api/health" else {"nodes": 1})
            return type("Response", (), {"status_code": 200, "json": lambda self: body})()

        def close(self):
            pass

    monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, "0.13.0", True, None))
    monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: OldOwner())
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[], anchor_roots=[str(config.db_path.parent)]))
        assert "restart it" in _anchor_notice(client).lower()  # the write still succeeded; say what was lost
    assert "anchor_roots" not in sent[-1]
    assert _anchor_notice(type("InProcess", (), {"service": object(), "capabilities": {}})()) is None


def test_remember_writes_and_corrects_preset_records(graph):
    _, run = graph
    missing = run("remember", "Keep retries at two", "--label", "Decision", "--id", "retry", success=False)
    assert "grag memory adopt" in missing.err
    run("memory", "adopt")
    saved = run("remember", "Keep retries at two within 30 s.", "--label", "Decision", "--id", "retry", "--title", "Retry budget",
                "--status", "accepted", "--scope", "router", "--track-history", "--source", "design review", "--json")
    node = run("inspect", "Decision:retry", "--json")["node"]
    assert (node["body"], node["title"], node["status"], node["scope"]) == ("Keep retries at two within 30 s.", "Retry budget", "accepted", "router")
    # A status-only correction keeps the text and records history.
    revised = run("remember", "--label", "Decision", "--id", "retry", "--status", "superseded", "--reason", "new SLA",
                  "--expected-revision", saved["revision"], "--json")
    node = run("inspect", "Decision:retry", "--json")["node"]
    assert node["status"] == "superseded" and node["body"] == "Keep retries at two within 30 s."
    assert node["_source"] == "design review"  # an update without --source keeps provenance
    assert "needs --id" in run("remember", "--label", "Decision", "--status", "done", success=False).err
    run("remember", "Default provenance", "--label", "Decision", "--id", "fresh")
    assert run("inspect", "Decision:fresh", "--json")["node"]["_source"] == "grag remember"
    assert revised["history"]["Decision:retry"] == "recorded"
    assert "need an existing table with those columns" in run("remember", "x", "--id", "m1", "--title", "t", success=False).err
    run("remember", "plain note", "--id", "m1")
    assert "no STRING column for: title" in run("remember", "--id", "m1", "--title", "t", success=False).err
    assert "Nothing to save" in run("remember", "--label", "Decision", "--id", "retry", success=False).err


def test_inspect_history_shows_the_replaced_version_and_remember_says_it_was_kept(graph):
    _, run = graph
    run("memory", "adopt")
    saved = run("remember", "Logical input sums all three buckets.", "--label", "Decision", "--id", "usage",
                "--title", "Usage", "--track-history", "--json")
    first = run("inspect", "Decision:usage", "--history", "--json")
    assert [e["sequence"] for e in first["history"]["entries"]] == [1] and "previous" not in first["history"]
    output = run("remember", "Logical input is uncached only now.", "--label", "Decision", "--id", "usage",
                 "--expected-revision", saved["revision"], "--reason", "source changed")
    assert "History: the previous version is kept; compare with 'grag inspect Decision:usage --history'." in output.out
    inspected = run("inspect", "Decision:usage", "--history", "--json")
    assert inspected["node"]["body"] == "Logical input is uncached only now."
    assert inspected["revision"] == run("inspect", "Decision:usage", "--json")["revision"]
    assert [e["sequence"] for e in inspected["history"]["entries"]] == [2, 1]
    assert inspected["history"]["previous"]["sequence"] == 1
    assert inspected["history"]["previous"]["node"]["body"] == "Logical input sums all three buckets."
    snapshot = run("inspect", "Decision:usage", "--revision", "1", "--json")
    assert snapshot["sequence"] == 1 and "revision" not in snapshot  # a snapshot is never a write guard
    assert snapshot["node"]["body"] == "Logical input sums all three buckets."
    assert "No recorded evidence revision 9" in run("inspect", "Decision:usage", "--revision", "9", success=False).err
    assert "add --history" in run("inspect", "Decision:usage", "--history-before", "2", success=False).err
    older = run("inspect", "Decision:usage", "--history", "--history-before", "2", "--json")["history"]
    assert [e["sequence"] for e in older["entries"]] == [1] and "previous" not in older
    # Untracked records have no history; an unguarded overwrite says so.
    run("remember", "plain", "--label", "Decision", "--id", "plain")
    assert run("inspect", "Decision:plain", "--history", "--json")["history"]["entries"] == []
    assert "previous version was overwritten" in run("remember", "plainer", "--label", "Decision", "--id", "plain").out


def test_remember_refreshes_push_briefs(graph):
    config, run = graph
    brief_dir = config.db_path.parent / ".grag" / "brief"  # the fixture's cwd is the database folder
    brief_dir.mkdir(parents=True)
    run("memory", "adopt")
    (config.db_path.parent / "retry.py").write_text("MAX_RETRIES = 2\n")
    run("remember", "Keep retries at two.", "--label", "Decision", "--id", "retry", "--title", "Retry budget",
        "--source", "design review; retry.py:1", "--track-history")
    assert "Decision:retry" in (brief_dir / "INDEX.md").read_text()
    # A checkout-relative citation anchors, so the rendered note carries a freshness check.
    note = "".join(path.read_text() for path in brief_dir.rglob("*.md") if path.name != "INDEX.md")
    assert "none of 1 cited files changed since saved" in note


def test_plain_overwrite_still_succeeds_but_warns(graph):
    """Legacy scripts keep working; the silent loss now names the safer options."""
    _, run = graph
    first = run("remember", "first", "--id", "policy", "--json")
    assert first["history"] == {"Memory:policy": "created"} and first["warnings"] == []
    second = run("remember", "second", "--id", "policy", "--json")
    assert second["history"] == {"Memory:policy": "not_recorded"}
    assert len(second["warnings"]) == 1 and "--create-only" in second["warnings"][0]
    assert run("context", "Memory:policy", "--history", "--json")["history"]["entries"] == []
    human = run("remember", "third", "--id", "policy")
    assert "Warning: Memory:policy already existed" in human.out


def test_create_only_refuses_an_existing_id_without_enabling_history(graph):
    _, run = graph
    created = run("remember", "first", "--id", "policy", "--create-only", "--json")
    assert created["history"] == {"Memory:policy": "created"} and created["warnings"] == []
    failed = run("remember", "second", "--id", "policy", "--create-only", success=False)
    assert "conflict" in failed.err.lower()
    assert run("inspect", "Memory:policy", "--json")["node"]["text"] == "first"
    # Two writers creating the same ID: exactly one wins.
    other = run("remember", "other writer", "--id", "policy", "--create-only", success=False)
    assert "conflict" in other.err.lower()


def test_deliberate_overwrite_is_quiet_and_can_keep_history(graph):
    _, run = graph
    run("remember", "first", "--id", "policy")
    quiet = run("remember", "second", "--id", "policy", "--overwrite", "--json")
    assert quiet["history"] == {"Memory:policy": "not_recorded"} and quiet["warnings"] == []
    # With history: an existing untracked record is adopted with its old value as baseline.
    kept = run("remember", "third", "--id", "policy", "--overwrite", "--reason", "replace policy", "--json")
    assert kept["history"] == {"Memory:policy": "recorded"}
    again = run("remember", "fourth", "--id", "policy", "--overwrite", "--track-history", "--json")
    assert again["history"] == {"Memory:policy": "recorded"} and again["revision"] != kept["revision"]
    history = run("context", "Memory:policy", "--history", "--json")["history"]["entries"]
    assert len(history) >= 2
    assert "second" in run("context", "Memory:policy", "--revision", "0", "--json")["context"]
    # Missing IDs are simply created, tracked from the start.
    fresh = run("remember", "new", "--id", "fresh", "--overwrite", "--track-history", "--json")
    assert fresh["history"] == {"Memory:fresh": "created"}


def test_guarded_update_and_stale_or_absent_revisions(graph):
    _, run = graph
    saved = run("remember", "v1", "--id", "policy", "--track-history", "--json")
    updated = run("remember", "v2", "--id", "policy", "--expected-revision", saved["revision"], "--json")
    assert updated["history"] == {"Memory:policy": "recorded"} and updated["warnings"] == []
    stale = run("remember", "v3", "--id", "policy", "--expected-revision", saved["revision"], success=False)
    assert "conflict" in stale.err.lower()
    absent = run("remember", "v3", "--id", "policy", "--expected-revision", "absent", success=False)
    assert "conflict" in absent.err.lower()


@pytest.mark.parametrize("args", [
    ("--overwrite", "--expected-revision", "absent"),
    ("--create-only", "--overwrite"),
    ("--create-only", "--expected-revision", "absent"),
])
def test_contradictory_write_modes_are_rejected_before_writing(graph, args):
    _, run = graph
    error = run("remember", "x", "--id", "policy", *args, success=False)
    assert "remember --" in error.err
    assert "Memory:policy" not in run("search", "x", "--json")["included_node_ids"]


def test_custom_label_create_only_and_overwrite(graph):
    _, run = graph
    run("remember", "first", "--id", "a", "--label", "Note", "--create-only")
    assert "conflict" in run("remember", "dup", "--id", "a", "--label", "Note", "--create-only", success=False).err.lower()
    replaced = run("remember", "second", "--id", "a", "--label", "Note", "--overwrite", "--reason", "fix", "--json")
    assert replaced["history"] == {"Note:a": "recorded"} and replaced["node_id"] == "Note:a"
