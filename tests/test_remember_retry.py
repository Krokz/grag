"""Exact retries of `grag remember` replay, including new memories without --source.

The CLI used to pick the default "grag remember" provenance by asking whether the
memory already existed. The first attempt creates it, so the identical retry sent
source=None, hashed differently and failed with operation_id_conflict.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from grag import cli
from grag.admin import ServerInfo
from grag.api.main import create_app
from grag.config import GragConfig
from grag.core.types import UpsertNode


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


def _check_replay(run, args, node_id):
    first = run(*args, "--json")
    assert not first["replayed"]
    before = run("inspect", node_id, "--json")["node"]
    again = run(*args, "--json")
    assert again["replayed"] and again["revision"] == first["revision"]
    assert run("inspect", node_id, "--json")["node"] == before
    return before


def test_new_plain_memory_retry_replays_with_default_source(graph):
    _, run = graph
    node = _check_replay(run, ("remember", "hello", "--id", "note", "--operation-id", "op1"), "Memory:note")
    assert node["_source"] == "grag remember"
    conflict = run("remember", "changed", "--id", "note", "--operation-id", "op1", success=False)
    assert "different request" in conflict.err


def test_new_decision_retry_replays(graph):
    _, run = graph
    run("memory", "adopt")
    args = ("remember", "Keep retries at two.", "--label", "Decision", "--id", "retry", "--title", "Retry budget",
            "--track-history", "--operation-id", "d1")
    node = _check_replay(run, args, "Decision:retry")
    assert node["_source"] == "grag remember" and node["title"] == "Retry budget"
    history = run("context", "Decision:retry", "--history", "--json")["history"]["entries"]
    assert len(history) == 1


def test_update_without_source_keeps_provenance_and_replays(graph):
    _, run = graph
    saved = run("remember", "v1", "--id", "note", "--source", "design.md", "--track-history", "--json")
    args = ("remember", "v2", "--id", "note", "--expected-revision", saved["revision"], "--operation-id", "u1")
    node = _check_replay(run, args, "Memory:note")
    assert node["_source"] == "design.md"


def test_create_source_is_internal():
    assert "create_source" not in json.dumps(UpsertNode.model_json_schema())


def test_owner_backed_new_memory_retry_replays(graph, monkeypatch):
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
        node = _check_replay(run, ("remember", "shared", "--id", "s", "--operation-id", "o1"), "Memory:s")
        assert node["_source"] == "grag remember"
