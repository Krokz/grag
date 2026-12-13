"""Experimental MCP compact repository keys (GragConfig.mcp_compact_ids).

Identity is structural: only the repository slot of a code label's ID is ever
formatted or expanded. Every other key, text and property is rendered and stored
exactly as given, even when it equals or contains a repository key or an alias.
"""

from __future__ import annotations

import json
import re

import pytest

from grag.config import GragConfig
from grag.core.compact_ids import (
    CODE_LABELS,
    FOOTER_KEY,
    aliases,
    display,
    resolve_key,
    resolve_node_id,
)
from grag.core.errors import ConflictError, NotFoundError
from grag.core.serialize import estimate_tokens
from grag.mcp_server import server as mcp_server
from grag.service import GragService

A = "a" * 8


def _key(name: str, hexes: str) -> str:
    return f"{name}-{hexes.ljust(64, '0')}"


# --- pure functions -----------------------------------------------------------


def test_code_labels_match_the_code_ingest_schema():
    from grag.ingest.code import _CODE_NODE_TABLES

    assert {t.name for t in _CODE_NODE_TABLES} == CODE_LABELS


def test_aliases_shortest_unique_prefix_per_name():
    k1, k2 = _key("pkg", A + "1"), _key("pkg", A + "2")
    k3 = _key("other", A + "1")
    out = aliases([k1, k2, k3])
    assert out[k1] == "pkg-" + A + "1" and out[k2] == "pkg-" + A + "2"
    assert out[k3] == "other-" + A
    assert "legacy" not in aliases(["legacy"])
    full = _key("pkg", "1234abcd")
    assert aliases([full, "pkg-1234abcd"])[full] == "pkg-1234abcd0"  # never equals a key


def test_display_formats_only_the_repository_slot_of_code_ids():
    full = _key("pkg", A)
    m = {full: f"pkg-{A}"}
    assert display(f"Function:{full}:src/{full}/m.py#f", m) == f"Function:pkg-{A}:src/{full}/m.py#f"
    assert display(f"Repo:{full}", m) == f"Repo:pkg-{A}"
    for literal in (f"Note:{full}", f"Note:{full}:m.py#f", f"Decision:x {full}", f"Function:{full}"):
        assert display(literal, m) == literal  # not a code slot
    assert display(f"Function:{full}:m.py#f", {}) == f"Function:{full}:m.py#f"


def test_resolve_expands_only_code_slots_and_refuses_unsafe_aliases():
    k1, k2 = _key("pkg", A + "1"), _key("pkg", A + "2")
    keys = [k1, k2]
    for full, alias in aliases(keys).items():
        assert resolve_node_id(f"Function:{alias}:m.py#f", keys) == f"Function:{full}:m.py#f"
        assert resolve_key("Repo", alias, keys) == full
        # Any non-code label keeps its key, alias-shaped or not.
        assert resolve_key("Note", alias, keys) == alias
        assert resolve_key("Note", f"{alias}:m.py#f", keys) == f"{alias}:m.py#f"
        # An alias-shaped path segment is data, not a slot.
        path = f"Function:{full}:src/{alias}/m.py#f"
        assert resolve_node_id(path, keys) == path
    # Full or unknown-shaped keys pass through for the normal not-found handling.
    assert resolve_key("Function", f"{k1}:m.py#f", keys) == f"{k1}:m.py#f"
    assert resolve_key("Function", f"{_key('pkg', 'f' * 8)}:m.py", keys) == f"{_key('pkg', 'f' * 8)}:m.py"
    assert resolve_key("Function", "notakey:m.py", keys) == "notakey:m.py"
    with pytest.raises(ConflictError) as err:
        resolve_key("Function", f"pkg-{A}:m.py#f", keys)
    assert err.value.code == "ambiguous_compact_id"
    with pytest.raises(NotFoundError):
        resolve_key("Function", "pkg-deadbeef:m.py#f", keys)  # stale: no such repository
    legacy = "pkg-1234abcd"
    assert resolve_key("Function", f"{legacy}:x", [_key("pkg", "1234abcd"), legacy]) == f"{legacy}:x"


# --- through the MCP tools ----------------------------------------------------


@pytest.fixture()
def repos(tmp_path):
    out = []
    for parent, body in (("one", 'def shared_helper(x):\n    """Parse widget tokens."""\n    return x\n'),
                         ("two", 'def other_helper(y):\n    """Parse widget tokens too."""\n    return y\n')):
        pkg = tmp_path / parent / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "mod.py").write_text(body, encoding="utf-8")
        out.append(pkg)
    return out


def _service(tmp_path, compact_ids: bool, *paths) -> GragService:
    svc = GragService(GragConfig(db_path=tmp_path / f"c{int(compact_ids)}.lbdb", mcp_compact_ids=compact_ids))
    for p in paths:
        out = mcp_server.ingest_code(svc, [str(p)])
        assert not out.startswith("ERROR"), out
    return svc


def _footer(text: str) -> dict:
    return json.loads(text.rsplit("\n---\n", 1)[-1])


def _cypher(svc, query: str) -> list:
    out = mcp_server.cypher_query(svc, query)
    assert not out.startswith("ERROR"), out
    return json.loads(out)["rows"]


def _notes(svc) -> None:
    out = mcp_server.define_schema(
        svc, [{"name": "Note", "primary_key": "id", "properties": [{"name": "body"}]}],
        [{"name": "LINK", "from_label": "Note", "to_label": "Note"},
         {"name": "NOTE_ON", "from_label": "Note", "to_label": "Function"}])
    assert not out.startswith("ERROR"), out


def _note(key: str, body: str) -> dict:
    return {"label": "Note", "key": key, "properties": {"body": body}, "source": "test"}


def test_off_by_default_text_is_canonical(tmp_path, repos):
    assert GragConfig().mcp_compact_ids is False
    svc = _service(tmp_path, False, *repos)
    try:
        text = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=0)
        assert re.search(r"Function:pkg-[0-9a-f]{64}:", text) and FOOTER_KEY not in _footer(text)
    finally:
        svc.close()


def test_search_formats_code_ids_and_measures_the_text(tmp_path, repos):
    from grag.core.types import SearchRequest
    from grag.retrieval.packing import mcp_retrieval_text

    svc = _service(tmp_path, True, *repos)
    try:
        text = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=1)
        footer = _footer(text)
        mapping = footer[FOOTER_KEY]
        assert len(mapping) == 2 and len(set(mapping.values())) == 2  # same-named repos, distinct aliases
        for line in text.rsplit("\n---\n", 1)[0].splitlines():  # every ID position is compact
            for ident in [line.split(" ", 1)[0], *re.findall(r"-\[[^\]]*\]-> (\S+)", line)]:
                assert not re.match(r"^(Function|Module|Repo|Class|Constant):pkg-[0-9a-f]{64}", ident), line
        keys = svc.compact_repo_keys()
        for seed in footer["seeds"]:
            canonical = resolve_node_id(seed["id"], keys)
            assert _cypher(svc, f"MATCH (n) WHERE n.id = '{canonical.split(':', 1)[1]}' RETURN count(n)") == [[1]]
        resp = svc.search_knowledge(SearchRequest(query="parse widget tokens", top_k=4, hops=1), surface="mcp")
        assert mcp_retrieval_text(resp) == text
        assert resp.response_token_estimate == estimate_tokens(text)
        rest = svc.search_knowledge(SearchRequest(query="parse widget tokens", top_k=4, hops=1))
        assert not rest.id_aliases and FOOTER_KEY not in mcp_retrieval_text(rest)
    finally:
        svc.close()


@pytest.mark.parametrize("compact", [False, True])
def test_alias_shaped_note_keys_and_literal_text_are_user_data(tmp_path, repos, compact):
    """The v4 review probe: Notes keyed by a repo's short and full key, and text naming both."""
    svc = _service(tmp_path, compact, repos[0])
    try:
        full = _cypher(svc, "MATCH (r:Repo) RETURN r.id")[0][0]
        short = aliases([full])[full]
        _notes(svc)
        literal = f"Literal {full} and {short} and Function:{full}:mod.py#shared_helper"
        nodes = [_note(short, "SHORT_MARKER"), _note(full, "LONG_MARKER"), _note("probe", literal),
                 _note(f"{short}:mod.py#shared_helper", "COLON_MARKER")]
        assert not mcp_server.upsert_nodes(svc, nodes).startswith("ERROR")
        read = mcp_server.get_context(svc, [f"Note:{short}"], hops=0)
        assert "SHORT_MARKER" in read and "LONG_MARKER" not in read
        assert literal in mcp_server.get_context(svc, ["Note:probe"], hops=0)
        assert "COLON_MARKER" in mcp_server.get_context(svc, [f"Note:{short}:mod.py#shared_helper"], hops=0)
        # Both edge APIs keep non-code endpoints literal.
        edge = {"type": "LINK", "from_label": "Note", "from_key": short, "to_label": "Note", "to_key": "probe"}
        assert not mcp_server.upsert_nodes(svc, [nodes[2]], [edge], operation_id="e1").startswith("ERROR")
        colon = {**edge, "from_key": f"{short}:mod.py#shared_helper"}
        assert not mcp_server.upsert_edges(svc, [colon], operation_id="e2").startswith("ERROR")
        assert sorted(_cypher(svc, "MATCH (n:Note)-[:LINK]->(:Note) RETURN n.id")) == sorted(
            [[short], [f"{short}:mod.py#shared_helper"]])
    finally:
        svc.close()


def test_note_to_function_edges_store_canonical_ids_and_replay(tmp_path, repos):
    svc = _service(tmp_path, True, *repos)
    try:
        _notes(svc)
        amap = aliases(svc.compact_repo_keys())
        fulls = {f.split(":")[0]: f for (f,) in _cypher(svc, "MATCH (f:Function) RETURN f.id")}
        (k1, f1), (k2, f2) = sorted(fulls.items())
        alias1, alias2 = amap[k1] + f1[len(k1):], amap[k2] + f2[len(k2):]
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n1", "to_label": "Function", "to_key": alias1}
        first = json.loads(mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [edge], operation_id="op"))
        assert first["edges"] == 1 and not first["replayed"]
        # The same target spelled in full is the same canonical request: it replays.
        again = json.loads(mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [{**edge, "to_key": f1}],
                                                   operation_id="op"))
        assert again["replayed"] is True
        # A distinct target under the same operation_id is a conflict, never a rebind.
        other = mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [{**edge, "to_key": alias2}], operation_id="op")
        assert other.startswith("ERROR")
        assert not mcp_server.upsert_nodes(svc, [_note("n2", "also")]).startswith("ERROR")
        via_edges = {**edge, "from_key": "n2", "to_key": alias2}
        assert json.loads(mcp_server.upsert_edges(svc, [via_edges]))["edges"] == 1
        stored = sorted(_cypher(svc, "MATCH (n:Note)-[:NOTE_ON]->(f:Function) RETURN n.id, f.id"))
        assert stored == [["n1", f1], ["n2", f2]]
        assert mcp_server.get_context(svc, [f"Function:{alias1}"], hops=0) == \
            mcp_server.get_context(svc, [f"Function:{f1}"], hops=0)
    finally:
        svc.close()


def test_stale_ambiguous_and_missing_references_change_nothing(tmp_path, repos):
    svc = _service(tmp_path, True, repos[0])
    try:
        _notes(svc)
        assert not mcp_server.upsert_nodes(svc, [_note("n1", "x")]).startswith("ERROR")
        stale = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n1", "to_label": "Function",
                 "to_key": "pkg-deadbeef:mod.py#shared_helper"}
        for out in (mcp_server.upsert_edges(svc, [stale]), mcp_server.upsert_nodes(svc, [_note("n1", "y")], [stale]),
                    mcp_server.get_context(svc, ["Function:pkg-deadbeef:mod.py#shared_helper"], hops=0)):
            assert out.startswith("ERROR") and "matches no indexed repository" in out, out
        assert _cypher(svc, "MATCH ()-[e:NOTE_ON]->() RETURN count(e)") == [[0]]
        assert _cypher(svc, "MATCH (n:Note) RETURN n.body") == [["x"]]  # the refused upsert wrote nothing
        full = svc.compact_repo_keys()[0]
        missing = mcp_server.get_context(svc, [f"Function:{aliases([full])[full]}:mod.py#nope"], hops=0)
        assert not missing.startswith("ERROR") and _footer(missing)["included_node_ids"] == []
        svc.compact_repo_keys = lambda: [_key("pkg", A + "1"), _key("pkg", A + "2")]  # type: ignore[method-assign]
        out = mcp_server.get_context(svc, [f"Function:pkg-{A}:mod.py#f"], hops=0)
        assert out.startswith("ERROR") and "ambiguous_compact_id" in out
    finally:
        svc.close()


def test_paged_text_keeps_repository_keys_verbatim(tmp_path, repos):
    svc = _service(tmp_path, True, repos[0])
    try:
        full = svc.compact_repo_keys()[0]
        short = aliases([full])[full]
        _notes(svc)
        body = " ".join(f"see {full}" for _ in range(400))
        assert not mcp_server.upsert_nodes(svc, [_note("long", body)]).startswith("ERROR")
        offset, pages = 0, 0
        while offset is not None:
            page = mcp_server.get_context(svc, ["Note:long"], text_property="body", text_offset=offset,
                                          token_budget=1024)
            assert not page.startswith("ERROR"), page
            footer = _footer(page)
            assert footer["text_page"]["node_id"] == "Note:long" and FOOTER_KEY not in footer
            text = page.rsplit("\n---\n", 1)[0]
            assert full[:40] in text and f"{short} " not in text
            offset, pages = footer["text_page"]["next_offset"], pages + 1
        assert pages > 1
    finally:
        svc.close()


def test_audit_lists_v3_style_edges_without_changing_anything(tmp_path, repos):
    from compact_ids_audit import audit

    svc = _service(tmp_path, False, repos[0])
    db = svc.config.db_path
    try:
        full = _cypher(svc, "MATCH (r:Repo) RETURN r.id")[0][0]
        _notes(svc)
        mcp_server.upsert_nodes(svc, [_note(full, "L"), _note("probe", "P")])
        mcp_server.upsert_edges(svc, [{"type": "LINK", "from_label": "Note", "from_key": full,
                                       "to_label": "Note", "to_key": "probe"}])
        before = _cypher(svc, "MATCH (n:Note)-[:LINK]->(m) RETURN n.id, m.id")
    finally:
        svc.close()
    report = audit(db)
    assert [e["source"] for e in report["suspect_edges"]] == [f"Note:{full}"]
    assert report["review_nodes"] == [f"Note:{full}"] and report["changed"] is False
    svc = GragService(GragConfig(db_path=db))
    try:
        assert _cypher(svc, "MATCH (n:Note)-[:LINK]->(m) RETURN n.id, m.id") == before
    finally:
        svc.close()
