"""Opt-in retrieval diagnostics never change replies and never record query text."""

from __future__ import annotations

import json

import pytest

from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.types import SearchRequest
from grag.retrieval import trace as tracing
from grag.retrieval.search import search_knowledge
from grag.retrieval.trace import diagnose, retrieval_trace


@pytest.fixture()
def engine(tmp_path):
    engine = Engine(GragConfig(db_path=tmp_path / "trace.lbdb", buffer_pool_size=128 * 1024**2))
    engine.execute_write("CREATE NODE TABLE Function(id STRING PRIMARY KEY, name STRING, text STRING, _source STRING)")
    engine.execute_write("CREATE NODE TABLE Section(id STRING PRIMARY KEY, title STRING, text STRING, _source STRING)")
    for i in range(6):
        engine.execute_write("CREATE (n:Function {id: $id, name: $id, text: $t, _source: 'a.py'})",
                             {"id": f"f{i}", "t": f"retry budget helper {i}"})
        engine.execute_write("CREATE (n:Section {id: $id, title: $id, text: $t, _source: 'doc.md'})",
                             {"id": f"s{i}", "t": f"retry budget documentation {i}"})
    yield engine
    engine.close()


def test_trace_is_opt_in_and_reply_is_identical(engine, monkeypatch):
    monkeypatch.delenv(tracing.ENV, raising=False)
    request = SearchRequest(query="secret retry budget question", top_k=4, hops=0)
    plain = search_knowledge(engine, engine.config, request, surface="mcp")
    with retrieval_trace() as traces:
        traced = search_knowledge(engine, engine.config, request, surface="mcp")
    assert traced.model_dump() == plain.model_dump()
    assert len(traces) == 1
    record = traces[0]
    assert {"fts", "fused", "seeds", "prepack", "packed", "latency_ms", "query_sha256"} <= record.keys()
    assert set(record["latency_ms"]) >= {"lexical", "fusion", "expansion", "packing"}
    blob = json.dumps(record)
    assert "secret" not in blob and "retry budget helper" not in blob  # no query text or node bodies
    assert record["query_chars"] == len(request.query)
    # Outside the context nothing is collected.
    search_knowledge(engine, engine.config, request)
    assert len(traces) == 1


def test_environment_trace_appends_jsonl(engine, monkeypatch, tmp_path):
    path = tmp_path / "trace.jsonl"
    monkeypatch.setenv(tracing.ENV, str(path))
    search_knowledge(engine, engine.config, SearchRequest(query="retry budget", top_k=4, hops=0))
    search_knowledge(engine, engine.config, SearchRequest(query="retry budget", top_k=4, hops=1))
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["request"]["hops"] for line in lines] == [0, 1]
    monkeypatch.setenv(tracing.ENV, str(tmp_path / "missing" / "dir" / "x.jsonl"))
    search_knowledge(engine, engine.config, SearchRequest(query="retry budget", top_k=4))  # never fails a search


def _trace(**parts):
    base = {"fts": [], "vector": [], "fused": [], "seeds": [], "excluded": [], "prepack": [], "packed": []}
    return {**base, **parts}


@pytest.mark.parametrize(("trace", "stage"), [
    (None, "unavailable"),
    ({"error": "boom"}, "unavailable"),
    (_trace(excluded=["T"]), "lifecycle_suppressed"),
    (_trace(), "missing_candidate"),
    (_trace(fts=[["T", "Function", 1.0, 3]], fused=[["A", "Function", 1, 1], ["T", "Function", 0.5, 2]]), "label_cap"),
    (_trace(fts=[["T", "Function", 1.0, 9]],
            fused=[[f"S{i}", "Section", 1, i + 1] for i in range(8)] + [["T", "Function", 0.1, 9]]), "displaced_by_docs"),
    (_trace(fts=[["T", "Function", 1.0, 9]],
            fused=[[f"F{i}", "Function", 1, i + 1] for i in range(8)] + [["T", "Function", 0.1, 9]]), "poor_ordering"),
    (_trace(fts=[["T", "Function", 1, 1]], prepack=["T"]), "truncation"),
    (_trace(prepack=["T"], packed=["T"]), "delivered"),  # reached through expansion only
    (_trace(prepack=["T"], packed=["T"], push={"delivered": []}), "gate_abstention"),
    (_trace(prepack=["T"], packed=["T"], push={"delivered": [], "already_delivered": ["T"]}), "already_delivered"),
    (_trace(prepack=["T"], packed=["T"], push={"delivered": ["T"]}), "delivered"),
])
def test_diagnose_names_the_first_failing_stage(trace, stage):
    assert diagnose(trace, lambda node_id: node_id == "T") == stage
    assert stage in tracing.STAGES


def test_diff_refuses_mismatched_inputs_and_counts_changes():
    from retrieval_diff import diff

    row = {"scope": "code", "case": "c", "hops": 1, "budget": 2000, "query": "q", "candidate_hit": True,
           "top1_useful": False, "packed_navigation_hit": False, "selected_first_useful": None,
           "code_navigation": {"candidate_hit": True, "top1_useful": False, "packed_navigation_hit": False,
                               "selected_first_useful": None, "prepack_relevant_ids": []}}
    meta = dict.fromkeys(("corpus_commit", "corpus_sha256", "judgments_sha256", "code_gold_sha256", "source_policy", "surface"), "x")
    before = {**meta, "results": [row]}
    after = {**meta, "results": [{**row, "packed_navigation_hit": True, "selected_first_useful": 2,
                                  "code_navigation": {**row["code_navigation"], "candidate_hit": False}}]}
    result = diff(before, after)
    assert (result["gained"], result["lost"], result["unchanged_cases"]) == (2, 1, 0)
    with pytest.raises(ValueError, match="judgments_sha256"):
        diff(before, {**after, "judgments_sha256": "y"})
    with pytest.raises(ValueError, match="case matrices"):
        diff(before, {**after, "results": [{**row, "case": "d"}]})
