"""Combined audit/correctness + push-brief behaviour in one long-running owner.

A tracked note cites a checkout-relative file. The file is rewritten with the
same size and its exact old mtime restored after warm reads: every read path
(context, search, the next prompt in the same session) must notice, warn once,
and then stay quiet while nothing changes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from grag import brief, cli
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.client import GraphClient
from grag.config import GragConfig
from grag.core import source_anchors
from grag.core.types import EvidenceUpdate, QueryRequest, UpsertNode, UpsertNodesRequest

PROMPT = "What is the retry policy for the upstream router calls?"
UNRELATED = "What's the difference between a list and a tuple in Python?"


@pytest.fixture()
def owner(tmp_path, monkeypatch, capsys):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()  # project_root() resolves the writer's checkout here
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setattr(brief.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(brief, "_start_owner", lambda config: None)
    config = GragConfig(db_path=tmp_path / "memory.lbdb", buffer_pool_size=128 * 1024**2)
    apps: list[TestClient] = []

    def start():
        http = TestClient(create_app(config))
        http.__enter__()
        apps.append(http)
        monkeypatch.setattr("grag.admin.find_server", lambda db: ServerInfo(8471, "0.9.0", True, None))

        class Borrowed:
            def request(self, *args, **kwargs):
                kwargs.pop("timeout", None)
                return http.request(*args, **kwargs)

            def close(self):
                pass

        monkeypatch.setattr("grag.client.httpx2.Client", lambda **kw: Borrowed())
        monkeypatch.setattr("grag.service.GragService", lambda *a: pytest.fail("a second writer opened the graph"))
        return http

    def stop():
        apps.pop().__exit__(None, None, None)

    def run(*args, success=True):
        status = cli.main(["--db", str(config.db_path), *args])
        output = capsys.readouterr()
        assert status == (0 if success else 1), output
        return json.loads(output.out) if success and "--json" in args else output

    def hook(prompt, session="s1"):
        raw = brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session,
                                            "prompt": prompt, "cwd": str(checkout)}), config)
        return json.loads(raw)["hookSpecificOutput"]["additionalContext"] if raw else ""

    start()
    try:
        yield config, checkout, run, hook, start, stop
    finally:
        while apps:
            stop()


def _age(path: Path, seconds: int = 60) -> os.stat_result:
    earlier = path.stat().st_mtime_ns - seconds * 1_000_000_000
    os.utime(path, ns=(earlier, earlier))
    return path.stat()


def _rewrite_keeping_mtime(path: Path, text: str, before: os.stat_result) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def _changed(run):
    context = run("context", "Memory:retry-policy", "--json")["subgraph"]["nodes"][0]["properties"]
    search = run("search", "retry policy upstream router", "--json")
    seed = next(s for s in search["seeds"] if s["node"]["id"] == "Memory:retry-policy")
    return context.get("_source_changed"), seed["node"]["properties"].get("_source_changed")


def _save_note(run, checkout):
    policy = checkout / "policy.py"
    policy.write_text("retry=2\n", encoding="utf-8")
    before = _age(policy)
    saved = run("remember", "Retry policy: the upstream router retries twice.", "--id", "retry-policy",
                "--track-history", "--source", "design review; policy.py:1", "--json")
    stored = run("inspect", "Memory:retry-policy", "--json")["node"]["_source_files"]
    assert json.loads(stored)[0][:2] == ["policy.py", str(policy.resolve())]
    return policy, before, saved


def test_restored_mtime_edit_warns_once_on_every_read_path(owner):
    _, checkout, run, hook, *_ = owner
    policy, before, _ = _save_note(run, checkout)
    assert _changed(run) == (None, None)  # warm reads
    delivered = hook(PROMPT)
    assert "retries twice" in delivered and "none of 1 cited files changed" in delivered
    assert hook(PROMPT) == ""
    _rewrite_keeping_mtime(policy, "retry=5\n", before)
    assert _changed(run) == (["policy.py"], ["policy.py"])
    warning = hook(UNRELATED)
    assert warning.count("`Memory:retry-policy`") == 1 and "`policy.py`" in warning
    assert "retries twice" not in warning and len(warning) < 400
    assert hook(UNRELATED) == "" and hook(PROMPT) == ""  # silent while nothing changes


def test_deleted_restored_and_reedited_files(owner):
    _, checkout, run, hook, *_ = owner
    policy, _before, _ = _save_note(run, checkout)
    assert "retries twice" in hook(PROMPT)
    policy.unlink()
    assert "`policy.py (missing)`" in hook(UNRELATED)
    assert hook(UNRELATED) == ""
    policy.write_text("retry=2\n", encoding="utf-8")  # restored content: freshness is back, no noise
    assert hook(UNRELATED) == ""
    assert _changed(run) == (None, None)
    _rewrite_keeping_mtime(policy, "retry=7\n", policy.stat())
    assert "`policy.py`" in hook(UNRELATED)


def test_review_only_edit_keeps_the_pending_change_report(owner):
    _, checkout, run, _hook, *_ = owner
    policy, before, saved = _save_note(run, checkout)
    _rewrite_keeping_mtime(policy, "retry=5\n", before)
    with GraphClient(GragConfig(db_path=owner[0].db_path)) as client:
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Memory", key="retry-policy", expected_revision=saved["revision"],
            evidence=EvidenceUpdate(review="accepted"))]))
    assert _changed(run) == (["policy.py"], ["policy.py"])


def test_records_citing_one_file_hash_it_once_per_prompt(owner, monkeypatch):
    _, checkout, run, hook, *_ = owner
    policy, before, _ = _save_note(run, checkout)
    run("remember", "Router retries are capped by policy.py as well.", "--id", "retry-cap", "--track-history",
        "--source", "policy.py", "--json")
    hook(PROMPT)
    hook("How are router retries capped?")
    reads: list[str] = []
    real = source_anchors.Path.read_bytes

    def counting(self):
        reads.append(str(self))
        return real(self)

    monkeypatch.setattr(source_anchors.Path, "read_bytes", counting)
    _rewrite_keeping_mtime(policy, "retry=5\n", before)
    warning = hook(UNRELATED)
    assert "`Memory:retry-policy`" in warning and "`Memory:retry-cap`" in warning
    assert reads.count(str(policy.resolve())) == 1


def test_freshness_survives_graph_reopen(owner):
    _, checkout, run, hook, start, stop = owner
    policy, before, _ = _save_note(run, checkout)
    assert "retries twice" in hook(PROMPT)
    stop()
    start()
    _rewrite_keeping_mtime(policy, "retry=5\n", before)
    assert _changed(run) == (["policy.py"], ["policy.py"])
    assert "`policy.py`" in hook(UNRELATED)


def test_only_the_last_twenty_shown_records_are_rechecked(owner):
    config, checkout, run, _hook, *_ = owner
    files = []
    run("remember", "seed", "--id", "seed", "--json")  # creates the Memory table
    with GraphClient(config) as client:
        for i in range(brief.RECHECK_LIMIT + 1):
            path = checkout / f"f{i}.py"
            path.write_text("v1\n")
            files.append(path)
            client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
                label="Memory", key=f"n{i}", properties={"text": f"note {i}"}, source=str(path),
                expected_revision="absent", evidence=EvidenceUpdate())]))
    # Seed a session that was shown all 21 records, oldest first.
    with GraphClient(config) as client:
        seen = {}
        for i in range(brief.RECHECK_LIMIT + 1):
            rows = client.call("cypher_query", QueryRequest(
                cypher=f"MATCH (n:Memory) WHERE n.id = 'n{i}' RETURN n"))["rows"]
            seen[f"Memory:n{i}"] = rows[0][0]["_revision"] + "#"
        for path in files:
            path.write_text("v2\n")
        text, _ = brief.prompt_brief(client, UNRELATED, seen=seen)
    assert "`Memory:n0`" not in text  # beyond the limit: not rechecked
    assert all(f"`Memory:n{i}`" in text for i in range(1, brief.RECHECK_LIMIT + 1))


@pytest.mark.parametrize("change", ["retire", "supersede"])
def test_resync_removes_pages_of_records_that_left_current_evidence(owner, change):
    config, checkout, run, _hook, *_ = owner
    out = checkout / ".grag" / "brief"
    out.mkdir(parents=True)
    user_file = out / "Memory" / "my-notes.md"
    user_file.parent.mkdir()
    user_file.write_text("mine\n")
    _policy, _before, saved = _save_note(run, checkout)
    run("remember", "Retries are now five.", "--id", "retry-five", "--track-history", "--json")
    with GraphClient(config) as client:
        brief.sync(client, out)
    pages = sorted(p.name for p in (out / "Memory").glob("*.md"))
    assert any(p.startswith("retry-policy-") for p in pages)
    if change == "retire":
        run("retire", "Memory:retry-policy", "--expected-revision", saved["revision"], "--reason", "gone")
    else:
        with GraphClient(config) as client:
            client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
                label="Memory", key="retry-policy", expected_revision=saved["revision"],
                evidence=EvidenceUpdate(state="superseded", superseded_by="Memory:retry-five"))]))
    with GraphClient(config) as client:
        brief.resync(client, checkout)
    pages = sorted(p.name for p in (out / "Memory").glob("*.md"))
    assert not any(p.startswith("retry-policy-") for p in pages), pages
    assert any(p.startswith("retry-five-") for p in pages)
    assert "retry-policy" not in (out / "INDEX.md").read_text()
    assert user_file.read_text() == "mine\n"  # user files are never touched
