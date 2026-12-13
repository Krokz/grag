"""Static push-brief lifecycle: refresh after writes, manifest ownership, complete inventory."""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from grag import brief, cli
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.client import GraphClient
from grag.config import GragConfig, database_identity
from grag.core.types import (
    EvidenceUpdate,
    QueryRequest,
    UpsertNode,
    UpsertNodesRequest,
)


@pytest.fixture()
def checkout(tmp_path, monkeypatch, capsys):
    """A checkout with push briefs set up and a CLI runner against its database."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    monkeypatch.setattr(brief.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(brief, "_start_owner", lambda config: None)
    (tmp_path / ".git").mkdir()
    out = tmp_path / ".grag" / "brief"
    out.mkdir(parents=True)
    config = GragConfig(db_path=tmp_path / "memory.lbdb", buffer_pool_size=128 * 1024**2)

    def run(*args, success=True):
        status = cli.main(["--db", str(config.db_path), *args])
        output = capsys.readouterr()
        assert status == (0 if success else 1), output
        return json.loads(output.out) if success and "--json" in args else output

    run("memory", "adopt")
    return config, out, run


def _decide(run, key, title="Policy title", body="Check retry policy"):
    return run("remember", body, "--label", "Decision", "--id", key, "--title", title,
               "--track-history", "--json")


def _page(out, key, label="Decision"):
    return out / brief._file_name(f"{label}:{key}")


def _coherent(out):
    """INDEX.md links exactly the manifest's pages, and every one exists."""
    manifest = json.loads((out / brief.MANIFEST).read_text())["pages"]
    index = (out / "INDEX.md").read_text().split("## Preserved edits")[0]
    linked = {line.split("](", 1)[1].split(")", 1)[0] for line in index.splitlines() if "](" in line}
    assert linked == set(manifest), (linked, set(manifest))
    assert all((out / rel).exists() for rel in manifest)
    generated = {p.relative_to(out).as_posix() for p in out.glob("*/*.md") if not p.parent.name.startswith("_")}
    assert set(manifest) <= generated
    return manifest


def _revision(config, label, key):
    with GraphClient(config) as client:
        rows = client.call("cypher_query", QueryRequest(cypher=f"MATCH (n:{label}) WHERE n.id = '{key}' RETURN n"))
    return rows["rows"][0][0]["_revision"]


# -- cause 1: retire is reflected at once, through one post-commit path ---------------

def test_cli_retire_removes_page_and_index_entry_without_manual_sync(checkout):
    _config, out, run = checkout
    saved = _decide(run, "normal")
    _decide(run, "keep")
    assert _page(out, "normal").exists()
    run("retire", "Decision:normal", "--expected-revision", saved["revision"], "--reason", "done")
    assert not _page(out, "normal").exists() and _page(out, "keep").exists()
    assert "Decision:normal" not in (out / "INDEX.md").read_text()
    assert not (out / brief.STALE).exists()
    _coherent(out)


def test_refresh_failure_reports_without_implying_rollback_and_next_hook_reconciles(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal")
    real = brief.sync

    def broken(client, target):
        raise OSError("disk full")

    monkeypatch.setattr(brief, "sync", broken)
    result = run("retire", "Decision:normal", "--expected-revision", saved["revision"], "--json")
    assert result["node_id"] == "Decision:normal"  # the write is reported as saved
    err = run("inspect", "Decision:normal", "--json")
    assert err["node"]["_evidence_state"] == "retracted"
    assert _page(out, "normal").exists() and (out / brief.STALE).exists()
    monkeypatch.setattr(brief, "sync", real)
    brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hello there",
                                  "cwd": str(out.parent.parent)}), config, owner_only=False)
    assert not _page(out, "normal").exists() and not (out / brief.STALE).exists()
    _coherent(out)


def test_refresh_failure_message(checkout, monkeypatch, capsys):
    _config, _out, run = checkout
    monkeypatch.setattr(brief, "sync", lambda client, target: (_ for _ in ()).throw(OSError("disk full")))
    output = run("remember", "text", "--label", "Decision", "--id", "x", "--title", "T")
    assert "Saved Decision:x" in output.out
    assert "the write is saved" in output.err and "disk full" in output.err
    assert "roll" not in output.err.lower() and "not saved" not in output.err.lower()


def _borrow(monkeypatch, http):
    monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, "0.9.0", True, None))

    class Borrowed:
        def request(self, *args, **kwargs):
            return http.request(*args, **kwargs)

        def close(self):
            pass

    monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: Borrowed())


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_owner_refreshes_known_briefs_after_an_api_write(checkout, monkeypatch, tmp_path):
    """A retire through REST (as MCP would) refreshes the brief the owner knows from a hook."""
    config, out, run = checkout
    saved = _decide(run, "normal")
    monkeypatch.chdir(tmp_path.parent)  # the API write carries no checkout
    with TestClient(create_app(config)) as http:
        # A hook event from the checkout teaches the owner its brief directory.
        http.post("/api/brief/hook/claude", json={"hook_event_name": "UserPromptSubmit", "session_id": "s",
                                                  "prompt": "unrelated words here", "cwd": str(tmp_path)},
                  headers={"x-grag-server-id": database_identity(config.db_path)})
        reply = http.post("/api/nodes/upsert", json={"nodes": [{
            "label": "Decision", "key": "normal", "expected_revision": saved["revision"],
            "evidence": {"state": "retracted"}}]})
        assert reply.status_code == 200, reply.text
        assert _wait(lambda: not _page(out, "normal").exists() and not (out / brief.STALE).exists())
    _coherent(out)


# -- cause 2: ownership comes from the manifest, edits are preserved ------------------

def test_multiline_title_page_is_pruned_and_keeps_its_id_on_line_two(checkout):
    _config, out, run = checkout
    saved = _decide(run, "multi", title="Policy title\nsecond line")
    lines = _page(out, "multi").read_text().splitlines()
    assert lines[0] == "## Policy title second line" and lines[1].startswith("`Decision:multi`")
    run("retire", "Decision:multi", "--expected-revision", saved["revision"])
    assert not _page(out, "multi").exists()


def test_annotated_page_of_retired_record_is_preserved_with_notice(checkout):
    _config, out, run = checkout
    saved = _decide(run, "edited")
    page = _page(out, "edited")
    page.write_text(page.read_text() + "\nUser annotation.\n")
    run("retire", "Decision:edited", "--expected-revision", saved["revision"])
    assert not page.exists()
    kept = out / brief.PRESERVED / page.relative_to(out)
    assert "User annotation." in kept.read_text()
    index = (out / "INDEX.md").read_text()
    assert "## Preserved edits" in index and kept.relative_to(out).as_posix() in index


def test_annotated_page_of_updated_record_is_preserved_before_overwrite(checkout):
    _config, out, run = checkout
    saved = _decide(run, "edited")
    page = _page(out, "edited")
    page.write_text(page.read_text() + "\nUser annotation.\n")
    run("remember", "New policy text", "--label", "Decision", "--id", "edited", "--expected-revision",
        saved["revision"], "--track-history")
    assert "New policy text" in page.read_text() and "User annotation." not in page.read_text()
    assert "User annotation." in (out / brief.PRESERVED / page.relative_to(out)).read_text()


def test_user_files_and_malformed_pages_are_never_touched(checkout):
    _config, out, run = checkout
    saved = _decide(run, "normal")
    (out / "Decision").mkdir(exist_ok=True)
    mine = out / "Decision" / "my-notes-0123abcd.md"
    mine.write_text("# mine\n`Decision:other` hand-written\n")
    odd = out / "Decision" / f"normal-{brief._file_name('Decision:normal')[-11:-3]}x.md"
    odd.write_text("## heading\nno id line\n")
    notes = out / "notes.md"
    notes.write_text("top-level notes\n")
    run("retire", "Decision:normal", "--expected-revision", saved["revision"])
    assert mine.exists() and odd.exists() and notes.exists()


def test_migration_from_manifest_less_pages(checkout):
    """Pages from an earlier sync: unchanged ones are adopted or removed, edited ones preserved."""
    config, out, run = checkout
    a = _decide(run, "plain")
    b = _decide(run, "annotated")
    _decide(run, "current")
    (out / brief.MANIFEST).unlink()  # as left by a sync before the manifest existed
    annotated = _page(out, "annotated")
    annotated.write_text(annotated.read_text() + "\nmy note\n")
    with GraphClient(config) as client:
        for key, saved in (("plain", a), ("annotated", b)):
            client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
                label="Decision", key=key, expected_revision=saved["revision"],
                evidence=EvidenceUpdate(state="retracted"))]))
        result = brief.sync(client, out)
    assert not _page(out, "plain").exists() and not annotated.exists()
    assert _page(out, "current").exists()
    assert result["preserved"] == [f"{brief.PRESERVED}/{annotated.relative_to(out).as_posix()}"]
    assert not (out / brief.PRESERVED / _page(out, "current").relative_to(out)).exists()
    _coherent(out)


def test_interrupted_sync_is_recognised_and_finished(checkout, monkeypatch):
    config, out, run = checkout
    for key in ("a", "b", "c"):
        _decide(run, key)
    real = brief._atomic_write
    calls = {"n": 0}

    def crash_after_first_page(path, text):
        if path.suffix == ".md" and path.parent.name == "Decision":
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt("killed")
        real(path, text)

    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key=k, properties={"body": f"edited {k}"}) for k in ("a", "b", "c")]))
        monkeypatch.setattr(brief, "_atomic_write", crash_after_first_page)
        with pytest.raises(KeyboardInterrupt):
            brief.sync(client, out)
        monkeypatch.setattr(brief, "_atomic_write", real)
        (out / ".sync.lock").unlink(missing_ok=True)  # a killed process leaves its lock
        result = brief.sync(client, out)
    assert result["preserved"] == []
    assert all(f"edited {k}" in _page(out, k).read_text() for k in ("a", "b", "c"))
    _coherent(out)


def test_overlapping_syncs_serialize_and_stay_coherent(checkout):
    config, out, run = checkout
    for key in ("a", "b", "c", "d"):
        _decide(run, key)
    errors = []
    # One engine per process: the threads share one client's service.
    with GraphClient(config) as client:
        def go_shared():
            try:
                brief.sync(client, out)
            except Exception as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(exc)
        threads = [threading.Thread(target=go_shared) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert not errors
    assert len(_coherent(out)) == 4


# -- cause 3: a complete inventory, separate from the capped summary -----------------

def test_more_than_thirty_new_records_never_prune_an_older_current_page(checkout):
    config, out, run = checkout
    _decide(run, "keep")
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key=f"d{i}", properties={"title": f"Policy {i}", "body": "text"}) for i in range(135)]))
        result = brief.sync(client, out)
        session = brief.session_brief(client)
    assert _page(out, "keep").exists() and result["complete"]
    manifest = _coherent(out)
    assert len(manifest) == 136
    assert session.count("Decision:") == brief.INDEX_LIMIT and "full list" in session


def test_partial_listing_prunes_nothing(checkout, monkeypatch):
    config, out, run = checkout
    _decide(run, "keep")
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key=f"d{i}", properties={"title": f"P {i}", "body": "t"}) for i in range(120)]))
        brief.sync(client, out)
        before = sorted(p.name for p in out.glob("Decision/*.md"))
        real = client.call

        def fail_second_page(op, req=None):
            if op == "list_memories" and req.offset > 0:
                raise brief.GragError("transient")
            return real(op, req)

        monkeypatch.setattr(client, "call", fail_second_page)
        with pytest.raises(brief.GragError):
            brief.sync(client, out)
    assert sorted(p.name for p in out.glob("Decision/*.md")) == before


def test_shifting_listing_never_removes_a_current_page(checkout, monkeypatch):
    """Even when the listing misses a record, a page is removed only once confirmed non-current."""
    config, out, run = checkout
    _decide(run, "keep")
    _decide(run, "other")
    with GraphClient(config) as client:
        brief.sync(client, out)
        real = brief._inventory
        monkeypatch.setattr(brief, "_inventory", lambda c: ([i for i in real(c)[0] if i["key"] != "keep"], True))
        result = brief.sync(client, out)
    assert _page(out, "keep").exists() and result["removed"] == 0
    _coherent(out)


def test_large_body_is_never_read_as_retired(checkout):
    config, out, _run = checkout
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key="big", properties={"title": "Big", "body": "x " * 150_000})]))
        brief.sync(client, out)
        text = _page(out, "big").read_text()
        brief.sync(client, out)
    assert "grag inspect Decision:big" in text and _page(out, "big").exists()
    _coherent(out)


def test_superseded_and_deleted_records_leave_the_brief(checkout):
    config, out, run = checkout
    old = _decide(run, "old")
    _decide(run, "new")
    _decide(run, "gone")
    with GraphClient(config) as client:
        brief.sync(client, out)
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key="old", expected_revision=old["revision"],
            evidence=EvidenceUpdate(state="superseded", superseded_by="Decision:new"))]))
        client.service.engine.execute_write("MATCH (n:Decision) WHERE n.id = 'gone' DETACH DELETE n")
        result = brief.sync(client, out)
    assert not _page(out, "old").exists() and not _page(out, "gone").exists() and _page(out, "new").exists()
    assert result["removed"] == 2
    _coherent(out)


def test_session_brief_counts_match_index(checkout):
    config, out, run = checkout
    for key in ("a", "b"):
        _decide(run, key)
    with GraphClient(config) as client:
        session = brief.session_brief(client)
    index = (out / "INDEX.md").read_text()
    assert all(f"Decision:{k}" in session and f"Decision:{k}" in index for k in ("a", "b"))
