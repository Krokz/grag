"""Combined control: retry, brief lifecycle and diagnostics together, with tracing on and off."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from grag import brief
from grag.api.main import create_app
from grag.client import GraphClient
from grag.config import database_identity
from grag.core.types import (
    SearchRequest,
    SearchResponse,
    UpsertNode,
    UpsertNodesRequest,
)
from grag.retrieval import trace as tracing
from grag.retrieval.trace import diagnose, retrieval_trace
from test_brief import graph  # noqa: F401 - shared fixture

PROMPT = "Remind me how the router retry budget and deadline work for slow upstream calls."


def _event(session, prompt=PROMPT):
    return json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": prompt, "cwd": "."})


@pytest.mark.parametrize("similarity", [False, True])
def test_search_replies_are_identical_with_tracing_on_and_off(graph, similarity):  # noqa: F811
    config, _ = graph
    request = SearchRequest(query=PROMPT, top_k=5, hops=1, similarity=similarity)
    with GraphClient(config) as client:
        plain = client.call("search_knowledge", request)
        with retrieval_trace() as traces:
            traced = client.call("search_knowledge", request)
    assert traced == plain and len(traces) == 1
    assert ("similarity" in plain) == similarity  # unrequested fields stay off the wire
    assert traced["response_token_estimate"] == plain["response_token_estimate"]


def test_hook_outputs_are_identical_with_tracing_on_and_off(graph):  # noqa: F811
    config, _ = graph
    plain = brief.hook_claude(_event("off"), config, owner_only=False)
    with retrieval_trace() as traces:
        traced = brief.hook_claude(_event("on"), config, owner_only=False)
    assert traced == plain and "Two retries" in plain
    assert traces, "the selection search was traced"


def test_push_outcome_is_attached_to_the_selection_search(graph):  # noqa: F811
    config, _ = graph
    target = "Decision:retry-budget"
    with retrieval_trace() as traces:
        brief.hook_claude(_event("s"), config, owner_only=False)
        brief.hook_claude(_event("s"), config, owner_only=False)  # same session: already has it
        brief.hook_claude(_event("s", "What should I cook for dinner tonight with friends?"), config, owner_only=False)
    selection = [t for t in traces if "push" in t]
    assert len(selection) == 3
    first, second, unrelated = selection
    assert first["push"]["delivered"] == [target] and diagnose(first, lambda i: i == target) == "delivered"
    assert second["push"]["already_delivered"] == [target]
    assert diagnose(second, lambda i: i == target) == "already_delivered"
    assert unrelated["push"]["delivered"] == []
    # Retrieval-only traces never claim delivery.
    plain = [t for t in traces if "push" not in t]
    assert all(diagnose(t, lambda i: i == target) != "delivered" for t in plain)


def test_owner_hook_traces_and_replies_like_the_in_process_hook(graph, monkeypatch, tmp_path):  # noqa: F811
    config, _ = graph
    path = tmp_path / "owner-trace.jsonl"
    identity = database_identity(config.db_path)
    event = json.loads(_event("api"))
    with TestClient(create_app(config)) as http:
        off = http.post("/api/brief/hook/claude", json={**event, "session_id": "off"},
                        headers={"x-grag-server-id": identity})
        monkeypatch.setenv(tracing.ENV, str(path))
        on = http.post("/api/brief/hook/claude", json={**event, "session_id": "on"},
                       headers={"x-grag-server-id": identity})
    assert off.status_code == on.status_code == 200 and off.text == on.text
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    pushes = [line for line in lines if "push" in line and "query_sha256" not in line]
    searches = {line["trace_id"] for line in lines if "query_sha256" in line}
    assert pushes and all(p["trace_id"] in searches for p in pushes)
    assert PROMPT not in path.read_text()  # no raw prompt in traces


def test_owner_backed_writes_replay_and_refresh(graph, monkeypatch, tmp_path):  # noqa: F811
    config, _ = graph
    with TestClient(create_app(config)) as http:
        body = {"operation_id": "op", "nodes": [{"label": "Decision", "key": "new", "properties": {
            "title": "New", "body": "b"}, "create_source": None}]}
        body["nodes"][0].pop("create_source")
        first = http.post("/api/nodes/upsert", json=body)
        again = http.post("/api/nodes/upsert", json=body)
    assert first.status_code == again.status_code == 200
    assert again.json()["replayed"] and again.json()["revisions"] == first.json()["revisions"]


def test_schemas_carry_no_trace_or_internal_fields():
    blob = json.dumps([SearchRequest.model_json_schema(), SearchResponse.model_json_schema(),
                       UpsertNode.model_json_schema(), UpsertNodesRequest.model_json_schema()])
    for name in ("trace", "observed_revision", "create_source", "push"):
        assert name not in blob, name
