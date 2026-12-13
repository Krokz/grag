"""Experimental opt-in implementation intent (SearchRequest.intent): two independently ranked
lists, combined only at selection; the default path is unchanged. Disposable fixtures only."""
from __future__ import annotations

import json

import pytest

from grag.config import GragConfig
from grag.core.types import (
    CodeIngestRequest,
    IngestDocument,
    IngestRequest,
    SearchRequest,
)
from grag.retrieval.packing import mcp_retrieval_text
from grag.service import GragService

DOC = """# Delivery

## Retries

Outgoing messages are retried with backoff. Delivery retries, backoff delays and
retry budgets are described here; `send_with_backoff` performs them.

## Unrelated

Colour themes for the dashboard.
"""


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text(
        'def send_with_backoff(message, attempts=3):\n    """Send a message, sleeping between attempts."""\n    return message\n\n'
        'def render_theme(name):\n    """Pick dashboard colours."""\n    return name\n', encoding="utf-8")
    service = GragService(GragConfig(db_path=tmp_path / "g.lbdb", buffer_pool_size=128 * 1024**2))
    service.ingest_code(CodeIngestRequest(paths=[str(pkg)]))
    service.ingest(IngestRequest(sections=True, documents=[IngestDocument(source="docs/delivery.md", text=DOC)]))
    yield service
    service.close()


def _search(svc, query, **kw):
    return svc.search_knowledge(SearchRequest(query=query, top_k=4, hops=0, token_budget=2000, **kw), surface="mcp")


def test_default_is_unchanged_and_intent_is_opt_in(svc):
    assert SearchRequest(query="x").intent is None
    plain = _search(svc, "delivery retries backoff delays retry budgets")
    assert plain.selection is None and '"why"' not in mcp_retrieval_text(plain)


def test_intent_keeps_the_mixed_lead_and_adds_the_mentioned_function(svc):
    query = "delivery retries backoff delays retry budgets"
    plain = _search(svc, query)
    paired = _search(svc, query, intent="implementation")
    ids = [s.node.id for s in paired.seeds]
    assert ids[0] == plain.seeds[0].node.id and plain.seeds[0].node.label != "Function"
    fn = next(i for i in ids if i.startswith("Function:"))
    assert fn.endswith("#send_with_backoff") and ids.index(fn) == 1
    assert paired.selection[ids[0]] == "mixed_lead"
    assert paired.selection[fn].startswith("implementation: mentioned by")
    assert len(ids) == len(set(ids)) <= 4  # deduplicated, same top_k
    footer = json.loads(mcp_retrieval_text(paired).rsplit("\n---\n", 1)[1])
    assert {s["id"]: s.get("why") for s in footer["seeds"]}[fn] == paired.selection[fn]
    assert paired.response_token_estimate <= 2000


def test_intent_is_ignored_with_labels_and_harmless_without_matches(svc):
    query = "delivery retries backoff"
    scoped = _search(svc, query, labels=["Section"], intent="implementation")
    assert scoped.selection is None and all(s.node.label == "Section" for s in scoped.seeds)
    empty = _search(svc, "zzqx nonexistent vocabulary", intent="implementation")
    assert not empty.seeds and not empty.selection
