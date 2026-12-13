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
    base = {"fts": [], "vector": [], "fused": [], "seeds": [], "excluded": [], "prepack": [], "packed": [],
            "request": {"top_k": 8}}
    return {**base, **parts}


@pytest.mark.parametrize(("trace", "stage"), [
    (None, "unavailable"),
    ({"error": "boom"}, "unavailable"),
    (_trace(excluded=["T"]), "lifecycle_suppressed"),
    (_trace(), "not_reached"),
    (_trace(fts=[["T", "Function", 1.0, 3]], fused=[["A", "Function", 1, 1], ["T", "Function", 0.5, 2]]), "label_cap"),
    (_trace(fts=[["T", "Function", 1.0, 9]],
            fused=[[f"S{i}", "Section", 1, i + 1] for i in range(8)] + [["T", "Function", 0.1, 9]]), "not_selected"),
    (_trace(fts=[["T", "Function", 1, 1]], prepack=["T"]), "truncation"),
    (_trace(prepack=["T"], packed=["T"]), "packed"),  # reached through expansion only
    (_trace(prepack=["T"], packed=["T"], push={"delivered": []}), "gate_abstention"),
    (_trace(prepack=["T"], packed=["T"], push={"delivered": [], "already_delivered": ["T"]}), "already_delivered"),
    (_trace(prepack=["T"], packed=["T"], push={"delivered": ["T"]}), "delivered"),
])
def test_diagnose_names_the_first_failing_stage(trace, stage):
    assert diagnose(trace, lambda node_id: node_id == "T") == stage
    assert stage in tracing.STAGES


def test_doc_displacement_is_only_a_hypothesis():
    t = _trace(fts=[["T", "Function", 1.0, 9]],
               fused=[[f"S{i}", "Section", 1, i + 1] for i in range(8)] + [["T", "Function", 0.1, 9]])
    assert tracing.explain(t, lambda i: i == "T") == {"stage": "not_selected", "rank": 9, "hypothesis": "docs_ahead"}
    code_ahead = _trace(fts=[["T", "Function", 1.0, 9]],
                        fused=[[f"F{i}", "Function", 1, i + 1] for i in range(8)] + [["T", "Function", 0.1, 9]])
    assert "hypothesis" not in tracing.explain(code_ahead, lambda i: i == "T")


def test_missing_candidate_needs_a_reachability_check():
    t = _trace(fused=[["A", "Function", 1, 1]], fts=[["A", "Function", 1, 1]])
    assert diagnose(t, lambda i: i == "T") == "not_reached"
    assert diagnose(t, lambda i: i == "T", reachable=lambda: True) == "seed_selection"
    assert diagnose(t, lambda i: i == "T", reachable=lambda: False) == "missing_candidate"


def test_sampled_lists_without_the_target_are_indeterminate():
    full = {"packed": True, "prepack": True, "fts": True, "vector": True, "fused": True, "excluded": True}
    for key, stage_missing in (("packed", "packed"), ("prepack", "prepack"), ("fts", "candidates"),
                               ("excluded", "excluded")):
        t = _trace(complete={**full, key: False})
        assert tracing.explain(t, lambda i: i == "T") == {"stage": "indeterminate", "missing": stage_missing}
    # A target found in a sampled list is still conclusive.
    t = _trace(packed=["T"], complete={**full, "packed": False, "prepack": False})
    assert diagnose(t, lambda i: i == "T") == "packed"


def test_top_k_defaults_to_the_request():
    t = _trace(fts=[["T", "Function", 1, 3]], fused=[["A", "Function", 1, 1], ["B", "Function", 1, 2],
                                                   ["T", "Function", 1, 3]], request={"top_k": 2})
    assert diagnose(t, lambda i: i == "T") == "not_selected"
    assert diagnose(t, lambda i: i == "T", top_k=3) == "label_cap"


def _wide(engine, n, label="Function"):
    engine.execute_write("CREATE NODE TABLE IF NOT EXISTS Wide(id STRING PRIMARY KEY, name STRING, text STRING, _source STRING)")
    engine.execute_write("CREATE REL TABLE IF NOT EXISTS CALLS(FROM Function TO Wide)")
    engine.execute_write("CREATE (:Function {id:'zzroot', name:'zzroot', text:'retrybudget', _source:'root.py'})")
    engine.execute_write(f"UNWIND range(1,{n}) AS i CREATE (:Wide {{id: 'aa'+cast(i AS STRING), name:'helper', "
                         f"text:'worker', _source:'a.py'}})")
    engine.execute_write("MATCH (a:Function), (b:Wide) WHERE a.id='zzroot' CREATE (a)-[:CALLS]->(b)")


@pytest.mark.parametrize("n", [255, 256, 257, 301])
def test_wide_expansion_keeps_the_seed_and_reports_totals(engine, n):
    _wide(engine, n)
    request = SearchRequest(query="retrybudget", hops=1, top_k=1)
    plain = search_knowledge(engine, engine.config, request, surface="mcp")
    with retrieval_trace() as traces:
        response = search_knowledge(engine, engine.config, request, surface="mcp")
    assert response.model_dump() == plain.model_dump()
    t = traces[0]
    assert t["prepack"][0] == "Function:zzroot"
    assert t["totals"]["prepack"] == n + 1 and t["complete"]["prepack"] == (n + 1 <= tracing.MAX_LIST)
    assert len(t["prepack"]) == min(n + 1, tracing.MAX_LIST)
    assert t["totals"]["packed"] == len(response.subgraph.nodes)
    assert diagnose(t, lambda i: i == "Function:zzroot") == "packed"
    # A neighbor outside both samples: indeterminate rather than an invented cause.
    target = f"Wide:aa{n}"
    stage = diagnose(t, lambda i: i == target)
    if target in t["packed"]:
        assert stage == "packed"
    elif target in t["prepack"]:
        assert stage == "truncation"
    else:
        assert n + 1 > tracing.MAX_LIST and stage == "indeterminate"


def test_multiple_labels_and_omitted_candidates(engine):
    request = SearchRequest(query="retry budget", top_k=2, hops=0)
    with retrieval_trace() as traces:
        response = search_knowledge(engine, engine.config, request)
    t = traces[0]
    labels = {row[1] for row in t["fused"]}
    assert labels == {"Function", "Section"}
    packed = {n.id for n in response.subgraph.nodes}
    unselected = next(row[0] for row in t["fused"] if row[0] not in packed)
    assert diagnose(t, lambda i: i == unselected) in {"label_cap", "not_selected"}
    assert diagnose(t, lambda i: i == "Function:nope") == "not_reached"


def test_push_outcome_is_correlated_with_its_search(engine):
    with retrieval_trace() as traces:
        search_knowledge(engine, engine.config, SearchRequest(query="retry budget", top_k=2, hops=0))
        first = traces[0]["packed"][0]
        tracing.record_push_outcome(delivered=[], considered=[first])
    assert traces[0]["push"] == {"delivered": [], "already_delivered": [], "considered": [first]}
    assert diagnose(traces[0], lambda i: i == first) == "gate_abstention"
    tracing.record_push_outcome(delivered=[first])  # outside a trace: no effect, no error


def test_environment_push_outcome_is_a_correlated_line(engine, monkeypatch, tmp_path):
    path = tmp_path / "trace.jsonl"
    monkeypatch.setenv(tracing.ENV, str(path))
    search_knowledge(engine, engine.config, SearchRequest(query="retry budget", top_k=2, hops=0))
    tracing.record_push_outcome(delivered=["X"])
    search_line, push_line = (json.loads(line) for line in path.read_text().splitlines())
    assert push_line == {"trace_id": search_line["trace_id"], "push": {"delivered": ["X"], "already_delivered": [],
                                                                       "considered": []}}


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


def test_diff_reports_a_metric_absent_from_one_input():
    from retrieval_diff import diff

    row = {"scope": "code", "case": "c", "hops": 1, "budget": 2000, "query": "q", "candidate_hit": True,
           "top1_useful": False, "packed_navigation_hit": False, "selected_first_useful": None}
    meta = dict.fromkeys(("corpus_commit", "corpus_sha256", "judgments_sha256", "code_gold_sha256", "source_policy", "surface"), "x")
    trimmed = {k: v for k, v in row.items() if k != "top1_useful"}
    result = diff({**meta, "results": [row]}, {**meta, "results": [trimmed]})
    assert result["absent"] == [{"case": ["code", "c", 1, 2000], "gold": "mixed", "metric": "top1_useful",
                                 "missing_from": "after"}]
    assert (result["gained"], result["lost"]) == (0, 0)
