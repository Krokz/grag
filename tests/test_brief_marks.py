"""Pending-refresh marks: a mark published at any moment survives every older cleanup, across
threads and processes, with no shared lock; crashes leave a state the next prompt recovers.
All graphs are disposable fixtures."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import test_brief_lifecycle as lifecycle
from grag import brief
from grag.api.main import create_app
from grag.client import GraphClient
from grag.config import database_identity
from grag.service import GragService

checkout = lifecycle.checkout
_decide, _page, _wait = lifecycle._decide, lifecycle._page, lifecycle._wait


def _prompt(config, out: Path) -> None:
    brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hello there",
                                  "cwd": str(out.parent.parent)}), config, owner_only=False)


def _edit(run, body, *, success=True, key="normal"):
    revision = run("inspect", f"Decision:{key}", "--json")["revision"]
    args = ["remember", body, "--label", "Decision", "--id", key, "--title", "Policy title",
            "--expected-revision", revision]
    return run(*args, "--json") if success else run(*args)


def _env() -> dict:
    return {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}


# -- the race from the review: a publication just before the old mark is removed -------

@pytest.mark.parametrize("publisher", ["thread", "inline"])
@pytest.mark.parametrize("operation", ["refresh", "reconcile"])
def test_mark_published_at_the_last_cleanup_step_survives(checkout, monkeypatch, operation, publisher):
    """The older operation has already decided what to clear when the newer mark lands. The
    newer writer finishes before the delete (the worst case for an unprotected writer)."""
    config, out, run = checkout
    _decide(run, "normal")
    brief.mark_stale(out)
    real_unlink = Path.unlink
    newer: list[str] = []

    def before_unlink(path, *args, **kwargs):
        if path.parent == out / brief.STALE and not newer:
            if publisher == "thread":
                with ThreadPoolExecutor(1) as pool:
                    newer.append(pool.submit(brief.mark_stale, out).result(timeout=5))
            else:
                newer.append(brief.mark_stale(out))
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", before_unlink)
        with GraphClient(config) as client:
            assert getattr(brief, operation)(client, out) is None
    assert newer and brief.stale_tokens(out) == set(newer)
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert not (out / brief.STALE).exists()


def test_mark_published_after_the_snapshot_survives_a_slow_sync(checkout, monkeypatch):
    config, out, run = checkout
    _decide(run, "normal")
    older = brief.mark_stale(out)
    real = brief.sync
    newer = {}

    def slow_sync(client, target):
        newer["token"] = brief.mark_stale(target)  # a commit lands while pages are written
        return real(client, target)

    monkeypatch.setattr(brief, "sync", slow_sync)
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert brief.stale_tokens(out) == {newer["token"]} and older not in brief.stale_tokens(out)


# -- independent processes ---------------------------------------------------------

_WORKER = textwrap.dedent("""
    import json, sys, time
    from pathlib import Path
    from grag import brief
    role, target, log, count = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])
    with log.open("a") as stream:
        for _ in range(count):
            if role == "publish":
                stream.write(brief.mark_stale(target) + "\\n")
            elif role == "clean":
                seen = brief.stale_tokens(target)
                stream.write(json.dumps(sorted(seen)) + "\\n")
                stream.flush()
                brief._clear_marks(target, seen)
            else:  # hold: take a snapshot and never clear it (killed while syncing)
                stream.write(json.dumps(sorted(brief.stale_tokens(target))) + "\\n")
                stream.flush()
                time.sleep(60)
            stream.flush()
""")


def test_two_publishers_and_two_cleaners_in_separate_processes(tmp_path):
    """Exactly the marks some cleanup saw can disappear; every other published mark stays."""
    target = tmp_path / "brief"
    target.mkdir()
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    roles = [("publish", 300), ("publish", 300), ("clean", 400), ("clean", 400)]
    procs = [subprocess.Popen([  # noqa: S603 - fixed worker script
        sys.executable, str(script), role, str(target), str(tmp_path / f"{i}.log"), str(n)],
                              env=_env()) for i, (role, n) in enumerate(roles)]
    assert [p.wait(120) for p in procs] == [0, 0, 0, 0]
    published = {line for i in (0, 1) for line in (tmp_path / f"{i}.log").read_text().split()}
    seen = {token for i in (2, 3) for line in (tmp_path / f"{i}.log").read_text().splitlines() for token in json.loads(line)}
    assert len(published) == 600 and seen <= published
    assert brief.stale_tokens(target) == published - seen


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL is POSIX")
def test_killed_publisher_and_killed_sync_leave_marks_the_next_prompt_clears(checkout, tmp_path):
    config, out, run = checkout
    _decide(run, "normal")
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    publisher = subprocess.Popen([  # noqa: S603 - fixed worker script
        sys.executable, str(script), "publish", str(out), str(tmp_path / "p.log"), "100000"],
                                 env=_env())
    assert _wait(lambda: (tmp_path / "p.log").exists() and len((tmp_path / "p.log").read_text().split()) > 20)
    publisher.send_signal(signal.SIGKILL)
    publisher.wait(10)
    holder = subprocess.Popen([  # noqa: S603 - fixed worker script
        sys.executable, str(script), "hold", str(out), str(tmp_path / "h.log"), "1"], env=_env())
    assert _wait(lambda: (tmp_path / "h.log").exists() and (tmp_path / "h.log").read_text().strip())
    holder.send_signal(signal.SIGKILL)
    holder.wait(10)
    (out / brief.STALE / "torn").write_bytes(b"")  # a writer killed between create and write
    assert len(brief.stale_tokens(out)) > 20
    _prompt(config, out)
    assert not (out / brief.STALE).exists()
    lifecycle._coherent(out)


# -- older writers, write failures, owner shutdown ---------------------------------------

def test_legacy_single_file_mark_is_honoured_and_a_reissued_one_survives(checkout, monkeypatch):
    config, out, run = checkout
    saved = _decide(run, "normal", body="old body")
    legacy = out / brief.LEGACY_STALE
    legacy.write_text("123-1\n")
    real = brief.sync

    def older_writer_marks_mid_sync(client, target):
        legacy.write_text("456-2\n")  # an older grag rewrites the single file
        return real(client, target)

    monkeypatch.setattr(brief, "sync", older_writer_marks_mid_sync)
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert legacy.read_text() == "456-2\n" and not (out / brief.STALE).exists()
    monkeypatch.setattr(brief, "sync", real)
    with GraphClient(config) as client:
        assert brief.reconcile(client, out) is None
    assert not legacy.exists() and not (out / brief.STALE).exists()
    assert run("inspect", "Decision:normal", "--json")["revision"] == saved["revision"]


def test_mark_failure_still_syncs_and_says_no_rollback(checkout, monkeypatch):
    _config, out, run = checkout
    _decide(run, "normal", body="first")

    def no_marks(target):
        raise PermissionError("simulated read-only mark folder")

    monkeypatch.setattr(brief, "mark_stale", no_marks)
    _edit(run, "second body")
    assert "second body" in _page(out, "normal").read_text()  # the sync ran anyway
    real_sync = brief.sync
    monkeypatch.setattr(brief, "sync", lambda client, target: (_ for _ in ()).throw(OSError("disk full")))
    result = _edit(run, "third body", success=False)
    assert "the write is saved" in result.err and "no pending mark could be recorded" in result.err
    assert "rolled back" not in result.err
    assert "third body" in run("inspect", "Decision:normal", "--json")["node"]["body"]
    monkeypatch.setattr(brief, "sync", real_sync)
    run("brief", "sync")
    assert "third body" in _page(out, "normal").read_text()


def test_sync_failure_keeps_the_mark_until_a_later_prompt_succeeds(checkout, monkeypatch):
    config, out, run = checkout
    _decide(run, "normal", body="first")
    real_sync = brief.sync
    monkeypatch.setattr(brief, "sync", lambda client, target: (_ for _ in ()).throw(OSError("disk full")))
    result = _edit(run, "second body", success=False)
    assert "the write is saved" in result.err and "no pending mark" not in result.err
    assert brief.stale_tokens(out)
    _prompt(config, out)  # still failing: the mark stays
    assert brief.stale_tokens(out)
    monkeypatch.setattr(brief, "sync", real_sync)
    _prompt(config, out)
    assert not (out / brief.STALE).exists() and "second body" in _page(out, "normal").read_text()


def test_owner_shutdown_before_its_refresh_leaves_the_mark_for_the_next_prompt(checkout, monkeypatch, tmp_path):
    config, out, run = checkout
    saved = _decide(run, "normal", body="first")
    real_refresh = GragService._refresh_briefs

    def after_shutdown_began(self):
        assert _wait(lambda: self._closing)
        return real_refresh(self)

    monkeypatch.setattr(GragService, "_refresh_briefs", after_shutdown_began)
    monkeypatch.chdir(tmp_path.parent)
    headers = {"x-grag-server-id": database_identity(config.db_path)}
    hook = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "unrelated words here",
            "cwd": str(tmp_path)}
    with TestClient(create_app(config)) as http:
        http.post("/api/brief/hook/claude", json=hook, headers=headers)
        reply = http.post("/api/nodes/upsert", json={"nodes": [{
            "label": "Decision", "key": "normal", "expected_revision": saved["revision"],
            "properties": {"body": "written just before shutdown"}}]})
        assert reply.status_code == 200, reply.text
        revision = reply.json()["revisions"]["Decision:normal"]
        assert brief.stale_tokens(out)
    assert brief.stale_tokens(out) and "first" in _page(out, "normal").read_text()
    _prompt(config, out)
    assert not (out / brief.STALE).exists()
    assert "written just before shutdown" in _page(out, "normal").read_text()
    assert run("inspect", "Decision:normal", "--json")["revision"] == revision


def test_owner_syncs_even_when_it_cannot_record_a_mark(checkout, monkeypatch, tmp_path):
    config, out, run = checkout
    saved = _decide(run, "normal", body="first")
    monkeypatch.setattr(brief, "mark_stale", lambda target: (_ for _ in ()).throw(PermissionError("read-only")))
    monkeypatch.chdir(tmp_path.parent)
    headers = {"x-grag-server-id": database_identity(config.db_path)}
    hook = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "unrelated words here",
            "cwd": str(tmp_path)}
    with TestClient(create_app(config)) as http:
        http.post("/api/brief/hook/claude", json=hook, headers=headers)
        reply = http.post("/api/nodes/upsert", json={"nodes": [{
            "label": "Decision", "key": "normal", "expected_revision": saved["revision"],
            "properties": {"body": "unmarked but synced"}}]})
        assert reply.status_code == 200, reply.text
        assert _wait(lambda: "unmarked but synced" in _page(out, "normal").read_text())


def test_marks_need_no_lock_file(checkout):
    _config, out, _run = checkout
    started = time.monotonic()
    tokens = {brief.mark_stale(out) for _ in range(200)}
    assert len(tokens) == 200 and brief.stale_tokens(out) == tokens
    assert not list(out.glob("*.lock")) and time.monotonic() - started < 10
