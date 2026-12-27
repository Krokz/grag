"""Relevant graph neighbors keep a compact citation when seed prose fills the budget."""
from __future__ import annotations

from grag.core.types import EdgeRecord, NodeRecord, Subgraph
from grag.retrieval.packing import (
    _overlap,
    _reserved_neighbors,
    mcp_retrieval_text,
    pack_search_response,
)
from grag.retrieval.search import ScoredNode

REPO = "repo-" + "ab" * 32  # code IDs carry a long repository key, like real ones
QUERY = "how does code ingestion identify repositories"


def _fn(name, doc, line, **extra):
    return NodeRecord(id=f"Function:{REPO}:ingest/code.py#{name}", label="Function", properties={
        "name": name, "docstring": doc, "signature": f"def {name}():", "line_start": line,
        "line_end": line + 5, "_source": "src/ingest/code.py", "_revision": f"{line:064x}",
        "_source_state": "current", **extra})


def _graph(extra_neighbor_props=None):
    prose = "Walks the tree and parses modules for the code ingestion pipeline. " * 6
    seeds = [_fn(f"seed_{i}", prose, 100 * (i + 1)) for i in range(6)]
    target = _fn("_repo_id", "Stable repo key that cannot collide with a same-named directory.", 10,
                 **(extra_neighbor_props or {}))
    hub = _fn("_prune_code_edges", "Delete stale edges after a refresh.", 20)  # touches two seeds
    module = NodeRecord(id=f"Module:{REPO}:ingest/code.py", label="Module",
                        properties={"name": "ingest.code", "_source": "src/ingest/code.py", "_revision": "e" * 64})
    edges = [
        EdgeRecord(id="c1", type="CALLS", source=seeds[0].id, target=target.id),
        EdgeRecord(id="c2", type="CALLS", source=seeds[0].id, target=hub.id),
        EdgeRecord(id="c3", type="CALLS", source=seeds[1].id, target=hub.id),
        EdgeRecord(id="m1", type="CONTAINS_MODULE_FUNCTION", source=module.id, target=seeds[2].id),
    ]
    return Subgraph(nodes=[*seeds, module, hub, target], edges=edges), seeds, target, hub


def _pack(query, budget=900, **kw):
    sub, seeds, target, hub = _graph(**kw)
    scored = [ScoredNode(node=n, score=1 / (i + 1), match="fts") for i, n in enumerate(seeds)]
    return pack_search_response(sub, scored, budget, query=query, surface="mcp"), seeds, target, hub


def test_prefix_overlap_matches_abbreviated_identifiers():
    assert _overlap({"repositories", "identify"}, {"repo", "id"}) == 1
    assert _overlap({"retired"}, {"retire"}) == 1
    assert _overlap({"id"}, {"identify"}) == 0  # short terms must match exactly


def test_relevant_neighbor_keeps_a_cited_line_and_connecting_edge():
    resp, seeds, target, _hub = _pack(QUERY)
    nodes = resp.subgraph.node_map()
    assert target.id in nodes
    cited = nodes[target.id].properties
    assert cited["_source"] == "src/ingest/code.py" and cited["line_start"] == 10
    assert cited["_revision"] == target.properties["_revision"]  # guard token survives
    assert any({e.source, e.target} == {seeds[0].id, target.id} for e in resp.subgraph.edges)
    # Coherent topology: every packed edge joins two packed nodes.
    assert all(e.source in nodes and e.target in nodes for e in resp.subgraph.edges)
    assert all(s.id in nodes for s in seeds[:1])
    assert resp.truncated and resp.response_token_estimate <= 900
    assert target.id in mcp_retrieval_text(resp)


def test_neighbors_are_not_forced_into_unrelated_results():
    sub, seeds, *_ = _graph()
    scored = [ScoredNode(node=n, score=1, match="fts") for n in seeds]
    assert _reserved_neighbors(sub, scored, "unrelated weather forecast", 3) == []
    # Terms every seed already covers add nothing; modules never qualify.
    picked = _reserved_neighbors(sub, scored, QUERY, 3)
    assert picked[0].endswith("#_repo_id")
    assert not any(p.startswith("Module:") for p in picked)


def test_reserved_neighbor_keeps_lifecycle_qualifiers():
    resp, _, target, _ = _pack(QUERY, extra_neighbor_props={"_evidence_state": "disputed"})
    node = resp.subgraph.node_map().get(target.id)
    assert node is None or node.properties["_evidence_state"] == "disputed"


def test_ample_budget_is_unchanged_by_reservation():
    resp, seeds, target, hub = _pack(QUERY, budget=20_000)
    assert not resp.truncated
    nodes = resp.subgraph.node_map()
    assert {target.id, hub.id, *(s.id for s in seeds)} <= set(nodes)
