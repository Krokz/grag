"""Opt-in hex-aware token estimate; the bytes/4 default is unchanged."""
from __future__ import annotations

import json

import pytest

from grag.config import GragConfig
from grag.core.serialize import estimate_tokens, token_estimator
from grag.core.types import EdgeRecord, NodeRecord, Subgraph
from grag.retrieval.packing import mcp_retrieval_text, pack_search_response
from grag.retrieval.search import ScoredNode

HASH = "0123456789abcdef" * 4


def test_bytes_default_is_unchanged():
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens(HASH) == 16
    assert estimate_tokens("é" * 4) == 2  # UTF-8 bytes, not characters


def test_hex_estimator_charges_hash_runs_only():
    assert estimate_tokens(HASH, "hex") == 39  # ceil(64 * 0.6)
    assert estimate_tokens("plain words", "hex") == estimate_tokens("plain words")
    assert estimate_tokens("abc123", "hex") == 2  # short runs are ordinary text
    assert estimate_tokens(HASH.upper(), "hex") == 16  # only lowercase hex is charged
    assert estimate_tokens("長い" + HASH, "hex") == 2 + 39
    with token_estimator("hex"):
        assert estimate_tokens(HASH) == 39
    assert estimate_tokens(HASH) == 16


def test_env_selects_estimator(monkeypatch):
    monkeypatch.setenv("GRAG_TOKEN_ESTIMATOR", "hex")
    assert GragConfig.from_env().token_estimator == "hex"  # noqa: S105
    monkeypatch.setenv("GRAG_TOKEN_ESTIMATOR", "tiktoken")
    with pytest.raises(ValueError):
        GragConfig.from_env()


def _graph():
    nodes = [NodeRecord(id=f"Function:repo-{HASH}:m.py#f{i}", label="Function", properties={
        "name": f"f{i}", "docstring": "Parse the input carefully. " * 8, "line_start": i + 1, "line_end": i + 2,
        "_source": "m.py", "_revision": HASH}) for i in range(12)]
    edges = [EdgeRecord(id=f"e{i}", type="CALLS", source=nodes[0].id, target=nodes[i].id) for i in range(1, 12)]
    return Subgraph(nodes=nodes, edges=edges), [ScoredNode(node=n, score=1.0, match="fts") for n in nodes[:8]]


def test_hex_packing_reports_its_estimator_and_respects_the_budget():
    sub, seeds = _graph()
    default = pack_search_response(sub, seeds, 1500, query="parse", surface="mcp")
    assert "token_estimator" not in mcp_retrieval_text(default)
    with token_estimator("hex"):
        hexed = pack_search_response(sub, seeds, 1500, query="parse", surface="mcp")
        text = mcp_retrieval_text(hexed)
        assert estimate_tokens(text) == hexed.response_token_estimate <= 1500
    footer = json.loads(text.rpartition("\n---\n")[2])
    assert footer["token_estimator"] == "hex"  # noqa: S105
    # Charging hashes fairly packs less, never a different revision token.
    assert len(hexed.included_node_ids) <= len(default.included_node_ids)
    assert all(n.properties.get("_revision") in (None, HASH) for n in hexed.subgraph.nodes)


def test_search_and_context_use_the_configured_estimator(engine):
    from grag.core.mutate import define_schema, upsert_nodes
    from grag.core.types import (
        ContextRequest,
        DefineSchemaRequest,
        NodeTableSpec,
        PropertySpec,
        SearchRequest,
        UpsertNode,
        UpsertNodesRequest,
    )
    from grag.retrieval.context import get_context
    from grag.retrieval.search import search_knowledge

    define_schema(engine, engine.config, DefineSchemaRequest(
        node_tables=[NodeTableSpec(name="Decision", properties=[PropertySpec(name="body")])]))
    upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
        label="Decision", key="cache", properties={"body": "Cache buckets expire hourly."})]))
    config = engine.config.model_copy(update={"token_estimator": "hex"})
    found = search_knowledge(engine, config, SearchRequest(query="cache buckets", hops=0), surface="mcp")
    read = get_context(engine, config, ContextRequest(node_ids=["Decision:cache"], hops=0), surface="mcp")
    for resp in (found, read):
        text = mcp_retrieval_text(resp)
        assert '"token_estimator":"hex"' in text
        assert resp.response_token_estimate == estimate_tokens(text, "hex")
    plain = search_knowledge(engine, engine.config, SearchRequest(query="cache buckets", hops=0), surface="mcp")
    assert "token_estimator" not in mcp_retrieval_text(plain)
