"""Push-brief refresh never loses a local edit and never claims a clean brief it did not write.

Faults are simulated per page (a busy or unreadable file, a failed backup); every other
page must still be updated, the failed page must keep its ownership and the stale mark,
and a later refresh, prompt hook or owner refresh must finish the job without writing to
the graph again.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

import test_brief_lifecycle as lifecycle
from grag import brief
from grag.api.main import create_app
from grag.client import GraphClient
from grag.config import database_identity
from grag.core.types import EvidenceUpdate, UpsertNode, UpsertNodesRequest
from test_brief_lifecycle import _coherent, _decide, _page, _wait

checkout = lifecycle.checkout  # shared fixture


def _manifest(out: Path) -> dict:
    return json.loads((out / brief.MANIFEST).read_text())["pages"]


def _graph_state(run, node_id: str) -> tuple[str, int]:
    """(revision, history length): reconciliation must change neither."""
    got = run("inspect", node_id, "--history", "--json")
    return got["revision"], len(got["history"]["entries"])


def _preserved(out: Path) -> list[Path]:
    root = out / brief.PRESERVED
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.is_dir() else []


def _fault(monkeypatch, method: str, target: Path, exc: type[OSError] = PermissionError):
    """Make Path.<method> fail for one path only; returns a function that clears it."""
    original = getattr(Path, method)

    def failing(path, *args, **kwargs):
        if path == target:
            raise exc(f"simulated {method} fault")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, failing)
    return lambda: monkeypatch.setattr(Path, method, original)


def _retract(config, key: str, revision: str) -> None:
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key=key, expected_revision=revision, evidence=EvidenceUpdate(state="retracted"))]))


def _prompt(config, out: Path) -> None:
    brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hello there",
                                  "cwd": str(out.parent.parent)}), config, owner_only=False)


# -- failed removal --------------------------------------------------------------------

def test_busy_retired_page_keeps_ownership_warns_and_reconciles(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal")
    _decide(run, "keep")
    page, rel = _page(out, "normal"), _page(out, "normal").relative_to(out).as_posix()
    clear = _fault(monkeypatch, "unlink", page)
    result = run("retire", "Decision:normal", "--expected-revision", saved["revision"], "--reason", "done")
    assert "the write is saved" in result.err and rel in result.err
    assert run("inspect", "Decision:normal", "--json")["node"]["_evidence_state"] == "retracted"
    assert page.exists() and (out / brief.STALE).exists()
    assert rel in _manifest(out)  # still owned, so a retry can remove it
    index = (out / "INDEX.md").read_text()
    assert f"({rel})" not in index and "## Not updated" in index and rel in index
    before = _graph_state(run, "Decision:normal")
    with GraphClient(config) as client:
        assert "not removed" in (brief.reconcile(client, out) or "")  # still busy: still pending
    assert page.exists() and (out / brief.STALE).exists()
    clear()
    _prompt(config, out)
    assert not page.exists() and not (out / brief.STALE).exists()
    assert _graph_state(run, "Decision:normal") == before
    assert "## Not updated" not in (out / "INDEX.md").read_text()
    assert _preserved(out) == []  # the page was unedited: nothing to preserve
    assert set(_coherent(out)) == {_page(out, "keep").relative_to(out).as_posix()}


def test_busy_edited_page_across_repeated_retries_is_preserved_once(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "edited")
    page = _page(out, "edited")
    edit = page.read_bytes() + b"\nMy local note\n"
    page.write_bytes(edit)
    clear = _fault(monkeypatch, "unlink", page)
    run("retire", "Decision:edited", "--expected-revision", saved["revision"], "--reason", "done")
    with GraphClient(config) as client:
        for _ in range(3):
            assert brief.reconcile(client, out)
    assert page.read_bytes() == edit and (out / brief.STALE).exists()
    assert [p.read_bytes() for p in _preserved(out)] == [edit]  # one copy for one edit
    clear()
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert not page.exists() and not (out / brief.STALE).exists()
    assert [p.read_bytes() for p in _preserved(out)] == [edit]
    _coherent(out)


def test_already_missing_page_is_not_an_error(checkout):
    _config, out, run = checkout
    saved = _decide(run, "gone")
    _page(out, "gone").unlink()
    result = run("retire", "Decision:gone", "--expected-revision", saved["revision"], "--reason", "done")
    assert "not refreshed" not in result.err
    assert not (out / brief.STALE).exists() and _coherent(out) == {}


# -- local edits that cannot be read as text ------------------------------------------

def test_utf16_edit_is_preserved_byte_for_byte_and_page_regenerated(checkout):
    config, out, run = checkout
    _decide(run, "edited")
    page = _page(out, "edited")
    data = (page.read_text(encoding="utf-8") + "\nUser's local edit\n").encode("utf-16")
    page.write_bytes(data)
    with GraphClient(config) as client:
        assert brief.refresh(client, out) is None
    assert [p.read_bytes() for p in _preserved(out)] == [data]
    assert page.read_text(encoding="utf-8").startswith("## ")
    assert not (out / brief.STALE).exists()
    assert "## Preserved edits" in (out / "INDEX.md").read_text()
    _coherent(out)


def test_failed_backup_leaves_original_untouched_then_recovers(checkout, monkeypatch):
    config, out, run = checkout
    _decide(run, "edited", body="first body")
    page = _page(out, "edited")
    data = page.read_bytes().decode().encode("utf-16")
    page.write_bytes(data)
    target = out / brief.PRESERVED / page.relative_to(out)
    real = brief._atomic_write_bytes

    def no_backup(path, raw):
        if path == target:
            raise OSError("simulated full disk")
        real(path, raw)

    monkeypatch.setattr(brief, "_atomic_write_bytes", no_backup)
    run("remember", "second body", "--label", "Decision", "--id", "edited", "--title", "Policy title")
    assert page.read_bytes() == data  # never replaced without a verified copy
    assert (out / brief.STALE).exists() and _preserved(out) == []
    assert page.relative_to(out).as_posix() in _manifest(out)
    monkeypatch.setattr(brief, "_atomic_write_bytes", real)
    _prompt(config, out)
    assert [p.read_bytes() for p in _preserved(out)] == [data]
    assert "second body" in page.read_text(encoding="utf-8")
    assert not (out / brief.STALE).exists()
    _coherent(out)


def test_unreadable_page_is_left_alone_while_other_pages_update(checkout, monkeypatch):
    config, out, run = checkout
    _decide(run, "locked", body="old locked")
    _decide(run, "other", body="old other")
    page = _page(out, "locked")
    before = page.read_bytes()
    clear = _fault(monkeypatch, "read_bytes", page)
    with GraphClient(config) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[
            UpsertNode(label="Decision", key=k, properties={"body": f"new {k}"}) for k in ("locked", "other")]))
        err = brief.refresh(client, out)
    assert err and "unreadable" in err
    assert "new other" in _page(out, "other").read_text()  # isolated: the rest finished
    assert (out / brief.STALE).exists()
    clear()
    assert page.read_bytes() == before  # left exactly as it was
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert "new locked" in page.read_text() and not (out / brief.STALE).exists()
    assert _preserved(out) == []  # the page was ours, not an edit
    _coherent(out)


def test_unrelated_unowned_files_are_never_touched(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal")
    notes = out / "Decision" / "my-notes.md"
    notes.write_bytes("mine".encode("utf-16"))
    loose = out / "scratch.txt"
    loose.write_bytes(b"\xff\xfe raw")
    clear = _fault(monkeypatch, "unlink", _page(out, "normal"))
    run("retire", "Decision:normal", "--expected-revision", saved["revision"], "--reason", "done")
    clear()
    _prompt(config, out)
    assert notes.read_bytes() == "mine".encode("utf-16") and loose.read_bytes() == b"\xff\xfe raw"
    assert _preserved(out) == []


# -- stale marks, owner refresh --------------------------------------------------------

def test_newer_stale_mark_survives_an_overlapping_reconcile(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal")
    clear = _fault(monkeypatch, "unlink", _page(out, "normal"))
    run("retire", "Decision:normal", "--expected-revision", saved["revision"], "--reason", "done")
    clear()
    real = brief._not_current
    newer = {}

    def write_lands_mid_sync(client, ids):
        newer["token"] = brief.mark_stale(out)  # another committed write marks the brief
        return real(client, ids)

    monkeypatch.setattr(brief, "_not_current", write_lands_mid_sync)
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert not _page(out, "normal").exists()
    assert (out / brief.STALE).read_text().strip() == newer["token"]


def test_owner_refresh_failure_keeps_pending_until_prompt_reconciles(checkout, monkeypatch, tmp_path):
    config, out, run = checkout
    saved = _decide(run, "normal")
    page = _page(out, "normal")
    monkeypatch.chdir(tmp_path.parent)
    clear = _fault(monkeypatch, "unlink", page)
    headers = {"x-grag-server-id": database_identity(config.db_path)}
    hook = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "unrelated words here",
            "cwd": str(tmp_path)}
    with TestClient(create_app(config)) as http:
        http.post("/api/brief/hook/claude", json=hook, headers=headers)
        reply = http.post("/api/nodes/upsert", json={"nodes": [{
            "label": "Decision", "key": "normal", "expected_revision": saved["revision"],
            "evidence": {"state": "retracted"}}]})
        assert reply.status_code == 200, reply.text
        assert _wait(lambda: "## Not updated" in (out / "INDEX.md").read_text())
        assert page.exists() and (out / brief.STALE).exists()
        revision = reply.json()["revisions"]["Decision:normal"]
        clear()
        http.post("/api/brief/hook/claude", json=hook, headers=headers)  # the next prompt reconciles
        assert _wait(lambda: not page.exists() and not (out / brief.STALE).exists())
    assert run("inspect", "Decision:normal", "--json")["revision"] == revision
    _coherent(out)


def test_manual_sync_reports_incomplete_pages(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal")
    clear = _fault(monkeypatch, "unlink", _page(out, "normal"))
    _retract(config, "normal", saved["revision"])
    result = run("brief", "sync", "--out", str(out), success=False)
    assert "not removed" in result.err and _page(out, "normal").exists()
    clear()
    run("brief", "sync", "--out", str(out))
    assert not _page(out, "normal").exists()
    _coherent(out)
