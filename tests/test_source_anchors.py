"""Cited-source anchors on tracked memory: stored at write time, reported on reads."""
from __future__ import annotations

import json
import os

import pytest

from grag.core.mutate import define_schema, upsert_nodes
from grag.core.source_anchors import anchor_sources, changed_sources, cited_paths
from grag.core.types import (
    ContextRequest,
    DefineSchemaRequest,
    EvidenceUpdate,
    NodeTableSpec,
    PropertySpec,
    SearchRequest,
    UpsertNode,
    UpsertNodesRequest,
)
from grag.retrieval.context import get_context
from grag.retrieval.packing import mcp_retrieval_text
from grag.retrieval.search import search_knowledge


def test_cited_paths_keeps_files_and_drops_locations_dates_and_urls():
    source = "Discussion (user, 2026-09-17); svc/src/usage.py:80-85, /abs/x.py#L3-L9, https://x.io/a.py; README.md."
    assert cited_paths(source) == ["svc/src/usage.py", "/abs/x.py", "README.md"]


def test_anchor_and_change_detection(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    cited = root / "src" / "usage.py"
    cited.write_text("TOTAL = 1\n")
    encoded = anchor_sources("decision thread; src/usage.py:1, src/absent.py", [str(root)])
    anchors = json.loads(encoded)
    assert [a[0] for a in anchors] == ["src/usage.py"]  # unresolved citations are not anchored
    assert changed_sources(encoded) == []
    cited.write_text("TOTAL = 2\n")
    assert changed_sources(encoded) == ["src/usage.py"]
    cited.unlink()
    assert changed_sources(encoded) == ["src/usage.py (missing)"]
    assert anchor_sources("discussion only, no files", [str(root)]) is None


def test_a_rewrite_that_keeps_size_and_mtime_is_still_detected(tmp_path):
    # Windows advances mtimes about every 15 ms, so a quick rewrite can keep them.
    cited = tmp_path / "usage.py"
    cited.write_text("TOTAL = 1\n")
    before = cited.stat()
    encoded = anchor_sources(f"{cited}", [str(tmp_path)])
    assert changed_sources(encoded) == []
    cited.write_text("TOTAL = 2\n")
    os.utime(cited, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert changed_sources(encoded) == [str(cited)]


def _setup(engine):
    define_schema(engine, engine.config, DefineSchemaRequest(
        node_tables=[NodeTableSpec(name="Decision", properties=[PropertySpec(name="body")])]))


def _save(engine, key, body, source, **kwargs):
    return upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
        label="Decision", key=key, properties={"body": body}, source=source, **kwargs)]))


def _search(engine):
    return search_knowledge(engine, engine.config, SearchRequest(query="cache buckets", labels=["Decision"], hops=0))


def test_tracked_record_reports_changed_cited_file_on_reads(engine, tmp_path):
    _setup(engine)
    cited = tmp_path / "usage.py"
    cited.write_text("logical = uncached + cache_read + cache_write\n")
    _save(engine, "usage", "Input counts all three cache buckets.", f"discussion 2026-09-17; {cited}:1",
          expected_revision="absent", evidence=EvidenceUpdate())
    stored = engine.execute("MATCH (n:Decision {id:'usage'}) RETURN n._source_files").rows[0][0]
    assert json.loads(stored)[0][1] == str(cited.resolve())

    fresh = _search(engine)
    props = fresh.seeds[0].node.properties
    assert "_source_changed" not in props and "_source_files" not in props
    assert "_source_files" not in mcp_retrieval_text(fresh)

    cited.write_text("logical = uncached\n")
    stale = _search(engine)
    assert stale.seeds[0].node.properties["_source_changed"] == [str(cited)]
    assert "_source_changed" in mcp_retrieval_text(stale)
    assert f"CHANGED SINCE SAVED (_source_changed): {cited}. Recheck before relying on this record." in mcp_retrieval_text(stale)
    ctx = get_context(engine, engine.config, ContextRequest(node_ids=["Decision:usage"], hops=0))
    assert ctx.subgraph.nodes[0].properties["_source_changed"] == [str(cited)]


def test_anchor_does_not_change_the_guard_and_a_correction_reanchors(engine, tmp_path):
    _setup(engine)
    cited = tmp_path / "usage.py"
    cited.write_text("v1\n")
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited),
          expected_revision="absent", evidence=EvidenceUpdate())
    cited.write_text("v2\n")
    token = _search(engine).seeds[0].node.properties["_revision"]
    # The read token still guards the write after the cited file changed.
    result = _save(engine, "usage", "Input now counts uncached tokens only; cache buckets stay separate.", str(cited),
                   expected_revision=token, evidence=EvidenceUpdate(reason="usage.py changed"))
    assert result.history == {"Decision:usage": "recorded"}
    assert "_source_changed" not in _search(engine).seeds[0].node.properties


def test_untracked_writes_are_not_anchored(engine, tmp_path):
    _setup(engine)
    cited = tmp_path / "usage.py"
    cited.write_text("v1\n")
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited))
    columns = {row[1] for row in engine.execute("CALL TABLE_INFO('Decision') RETURN *").rows}
    if "_source_files" in columns:
        assert engine.execute("MATCH (n:Decision {id:'usage'}) RETURN n._source_files").rows[0][0] is None
    assert "_source_changed" not in _search(engine).seeds[0].node.properties


def test_review_only_updates_and_identical_resaves_keep_pending_changes(engine, tmp_path):
    """Regression: only a claim or source change re-anchors; other writes must not
    clear a pending change report without the claim being rechecked."""
    _setup(engine)
    cited = tmp_path / "usage.py"
    cited.write_text("v1\n")
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited),
          expected_revision="absent", evidence=EvidenceUpdate())
    cited.write_text("v2\n")
    token = _search(engine).seeds[0].node.properties["_revision"]
    upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
        label="Decision", key="usage", properties={}, expected_revision=token, evidence=EvidenceUpdate(review="accepted"))]))
    assert _search(engine).seeds[0].node.properties["_source_changed"] == [str(cited)]
    token = _search(engine).seeds[0].node.properties["_revision"]
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited), expected_revision=token)
    assert _search(engine).seeds[0].node.properties["_source_changed"] == [str(cited)]


def test_adopting_an_existing_record_without_a_claim_change_sets_no_anchor(engine, tmp_path):
    """An untracked record's check time is unknown, so adoption alone does not anchor."""
    _setup(engine)
    cited = tmp_path / "usage.py"
    cited.write_text("v1\n")
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited))
    row = engine.execute("MATCH (n:Decision {id:'usage'}) RETURN n").rows[0][0]
    from grag.core.revisions import content_revision
    _save(engine, "usage", "Input counts all three cache buckets.", str(cited),
          expected_revision=content_revision(row), evidence=EvidenceUpdate())
    assert engine.execute("MATCH (n:Decision {id:'usage'}) RETURN n._source_files").rows[0][0] is None


def test_status_only_updates_keep_pending_changes(engine, tmp_path):
    """Workflow status is not claim text: marking a record done must not clear a change report."""
    define_schema(engine, engine.config, DefineSchemaRequest(preset="memory"))
    cited = tmp_path / "retry.py"
    cited.write_text("v1\n")
    upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
        label="Decision", key="retry", properties={"body": "Retry twice.", "status": "accepted"}, source=f"design; {cited}",
        expected_revision="absent", evidence=EvidenceUpdate())]))
    cited.write_text("v2\n")
    def read():
        return search_knowledge(engine, engine.config, SearchRequest(query="retry twice", labels=["Decision"], hops=0)).seeds[0].node.properties

    upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
        label="Decision", key="retry", properties={"status": "done"}, expected_revision=read()["_revision"])]))
    assert read()["_source_changed"] == [str(cited)]


def test_writer_checkout_anchors_relative_citations_without_a_code_index(engine, tmp_path):
    _setup(engine)
    checkout = tmp_path / "checkout"
    (checkout / "svc").mkdir(parents=True)
    (checkout / "svc" / "usage.py").write_text("logical = uncached + cache_read\n")
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "usage.py").write_text("an unrelated file above the checkout\n")
    source = "discussion 2026-09-29; svc/usage.py:80"
    assert anchor_sources(source, []) is None  # no code index: nothing to resolve against
    # The checkout is used exactly (no ancestors) and before registered code roots.
    encoded = anchor_sources(source, [str(tmp_path / "other")], [str(checkout)])
    assert json.loads(encoded)[0][1] == str((checkout / "svc" / "usage.py").resolve())

    def save(key, operation_id, roots):
        return upsert_nodes(engine, engine.config, UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key=key, properties={"body": "Input counts cache buckets."}, source=source,
            expected_revision="absent", evidence=EvidenceUpdate())], operation_id=operation_id, anchor_roots=roots))

    first = save("usage", "op-1", [str(checkout)])
    stored = engine.execute("MATCH (n:Decision {id:'usage'}) RETURN n._source_files").rows[0][0]
    assert json.loads(stored)[0][0] == "svc/usage.py"
    # The checkout is resolution context, not payload: a retry from elsewhere replays.
    assert save("usage", "op-1", [str(tmp_path)]).revisions == first.revisions
    (checkout / "svc" / "usage.py").write_text("logical = uncached\n")
    assert _search(engine).seeds[0].node.properties["_source_changed"] == ["svc/usage.py"]


def test_anchor_roots_must_be_absolute():
    with pytest.raises(ValueError, match="absolute"):
        UpsertNodesRequest(nodes=[], anchor_roots=["relative/checkout"])


def _age(path, seconds=60):
    earlier = path.stat().st_mtime_ns - seconds * 1_000_000_000
    os.utime(path, ns=(earlier, earlier))
    return path.stat()


def _restore(path, before):
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_settled_file_rewritten_with_restored_mtime_after_a_warm_read(tmp_path):
    """Regression: a digest cached by (path, size, mtime) hid same-size edits that
    kept the mtime, once the file had been quiet for a few seconds."""
    cited = tmp_path / "policy.txt"
    cited.write_text("retry=2", encoding="utf-8")
    before = _age(cited)
    encoded = anchor_sources(str(cited), [str(tmp_path)])
    assert changed_sources(encoded) == []  # warm any cache
    cited.write_text("retry=5", encoding="utf-8")
    _restore(cited, before)
    assert changed_sources(encoded) == [str(cited)]


def test_settled_rewrite_is_reported_by_search_and_context_in_one_engine(engine, tmp_path):
    _setup(engine)
    cited = tmp_path / "policy.txt"
    cited.write_text("retry=2", encoding="utf-8")
    before = _age(cited)
    _save(engine, "usage", "Retry the cache buckets twice.", str(cited),
          expected_revision="absent", evidence=EvidenceUpdate())

    def flags():
        ctx = get_context(engine, engine.config, ContextRequest(node_ids=["Decision:usage"], hops=0))
        return (_search(engine).seeds[0].node.properties.get("_source_changed"),
                ctx.subgraph.nodes[0].properties.get("_source_changed"))

    assert flags() == (None, None)
    revision = _search(engine).seeds[0].node.properties["_revision"]
    cited.write_text("retry=5", encoding="utf-8")
    _restore(cited, before)
    assert flags() == ([str(cited)], [str(cited)])
    # The derived qualifier never enters the guard token.
    assert _search(engine).seeds[0].node.properties["_revision"] == revision


def test_replaced_file_and_directory_are_reported(tmp_path):
    cited = tmp_path / "policy.txt"
    cited.write_text("retry=2", encoding="utf-8")
    before = _age(cited)
    encoded = anchor_sources(str(cited), [str(tmp_path)])
    replacement = tmp_path / "new.txt"
    replacement.write_text("retry=7", encoding="utf-8")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, cited)
    assert changed_sources(encoded) == [str(cited)]
    cited.write_text("retry=2", encoding="utf-8")  # reverting the content clears the report
    assert changed_sources(encoded) == []
    cited.unlink()
    cited.mkdir()
    assert changed_sources(encoded) == [f"{cited} (missing)"]


def test_files_over_the_size_limit_are_not_anchored(tmp_path, monkeypatch):
    from grag.core import source_anchors
    monkeypatch.setattr(source_anchors, "MAX_FILE_BYTES", 8)
    small, large = tmp_path / "a.txt", tmp_path / "b.txt"
    small.write_text("12345678")
    large.write_text("123456789")
    anchors = json.loads(anchor_sources(f"{small} {large}", [str(tmp_path)]))
    assert [a[0] for a in anchors] == [str(small)]
    small.write_text("123456789")  # growing past the limit reads as missing, as before
    assert changed_sources(json.dumps(anchors)) == [f"{small} (missing)"]


def test_many_records_citing_one_file_hash_it_once_per_read(engine, tmp_path, monkeypatch):
    from pathlib import Path
    _setup(engine)
    cited = tmp_path / "shared.py"
    cited.write_text("v1\n")
    for i in range(5):
        _save(engine, f"usage{i}", f"Cache buckets rule {i}.", f"{cited}:{i + 1}",
              expected_revision="absent", evidence=EvidenceUpdate())
    reads: list[str] = []
    original = Path.read_bytes

    def counting(self):
        reads.append(str(self))
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", counting)
    first = _search(engine)
    assert len(first.seeds) == 5
    assert reads.count(str(cited.resolve())) == 1
    cited.write_text("v2\n")
    second = _search(engine)
    assert reads.count(str(cited.resolve())) == 2  # rehashed on the next request, once
    assert all(s.node.properties["_source_changed"] == [f"{cited}"] for s in second.seeds)
