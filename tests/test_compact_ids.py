"""Experimental MCP compact repository keys (GragConfig.mcp_compact_ids).

Aliases are display-only: only the repository slot of a code label's ID is ever
formatted, never into an existing key, and no input is ever expanded. Every key,
text and property a caller sends is read and stored exactly as given.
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
    looks_shortened,
    repo_keys,
)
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


def test_shape_is_used_for_messages_only():
    full = _key("pkg", A)
    assert looks_shortened(f"Function:pkg-{A}:m.py#f") and looks_shortened(f"Repo:pkg-{A}")
    assert not looks_shortened(f"Function:{full}:m.py#f") and not looks_shortened(f"Note:pkg-{A}")
    assert not looks_shortened("Function:notakey:m.py")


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


def _keys(svc) -> list[str]:
    return repo_keys(svc.engine)


def _canonical(node_id: str, mapping: dict) -> str:
    """What a client does with a displayed ID: expand its repository part from the footer map."""
    label, _, key = node_id.partition(":")
    repo, sep, rest = key.partition(":")
    return f"{label}:{mapping.get(repo, repo)}{sep}{rest}"


def _state(svc) -> list:
    """Everything a refused call must leave unchanged."""
    return [_cypher(svc, q) for q in ("MATCH (n:Note) RETURN n.id, n.body ORDER BY n.id",
                                      "MATCH (a)-[e]->(b) RETURN a.id, label(e), b.id ORDER BY a.id, b.id")]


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
        for seed in footer["seeds"]:
            canonical = _canonical(seed["id"], mapping)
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


def test_canonical_ids_link_store_and_replay(tmp_path, repos):
    svc = _service(tmp_path, True, *repos)
    try:
        _notes(svc)
        f1, f2 = sorted(f for (f,) in _cypher(svc, "MATCH (f:Function) RETURN f.id"))
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n1", "to_label": "Function", "to_key": f1}
        first = json.loads(mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [edge], operation_id="op"))
        assert first["edges"] == 1 and not first["replayed"]
        again = json.loads(mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [edge], operation_id="op"))
        assert again["replayed"] is True
        other = mcp_server.upsert_nodes(svc, [_note("n1", "uses")], [{**edge, "to_key": f2}], operation_id="op")
        assert other.startswith("ERROR")  # a distinct target under one operation_id is a conflict
        assert not mcp_server.upsert_nodes(svc, [_note("n2", "also")]).startswith("ERROR")
        assert json.loads(mcp_server.upsert_edges(svc, [{**edge, "from_key": "n2", "to_key": f2}]))["edges"] == 1
        assert sorted(_cypher(svc, "MATCH (n:Note)-[:NOTE_ON]->(f:Function) RETURN n.id, f.id")) == [["n1", f1], ["n2", f2]]
    finally:
        svc.close()


def test_displayed_aliases_are_refused_as_input_and_change_nothing(tmp_path, repos):
    """Copying a displayed ID into a read or a write is refused with the expansion rule, on
    both edge APIs, in both endpoint directions; stored state is unchanged after each."""
    svc = _service(tmp_path, True, *repos)
    try:
        _notes(svc)
        assert not mcp_server.define_schema(svc, rel_tables=[
            {"name": "EXPLAINED_BY", "from_label": "Function", "to_label": "Note"}]).startswith("ERROR")
        assert not mcp_server.upsert_nodes(svc, [_note("n1", "x")]).startswith("ERROR")
        text = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=0)
        footer = _footer(text)
        shown = footer["seeds"][0]["id"]
        assert shown != _canonical(shown, footer[FOOTER_KEY])
        key = shown.split(":", 1)[1]
        to_fn = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n1", "to_label": "Function", "to_key": key}
        from_fn = {"type": "EXPLAINED_BY", "from_label": "Function", "from_key": key, "to_label": "Note", "to_key": "n1"}
        before = _state(svc)
        for out in (mcp_server.upsert_edges(svc, [to_fn]), mcp_server.upsert_edges(svc, [from_fn]),
                    mcp_server.upsert_nodes(svc, [_note("n1", "changed")], [to_fn]),
                    mcp_server.upsert_nodes(svc, [_note("n3", "new")], [from_fn]),
                    mcp_server.get_context(svc, [shown], hops=0)):
            assert out.startswith("ERROR") and "display-only" in out and FOOTER_KEY in out, out
            assert _state(svc) == before
        # The documented expansion gives the canonical ID, which works.
        canonical = _canonical(shown, footer[FOOTER_KEY])
        assert "ERROR" not in mcp_server.get_context(svc, [canonical], hops=0)[:5]
        assert json.loads(mcp_server.upsert_edges(svc, [{**to_fn, "to_key": canonical.split(":", 1)[1]}]))["edges"] == 1
    finally:
        svc.close()


def test_literal_function_with_the_displayed_key_is_itself(tmp_path, repos):
    """The v5 review case: a real Function whose key equals the indexed one's alias form."""
    svc = _service(tmp_path, True, repos[0])
    try:
        full = _cypher(svc, "MATCH (f:Function) RETURN f.id")[0][0]
        before = _footer(mcp_server.get_context(svc, [f"Function:{full}"], hops=0))["included_node_ids"][0]
        short = before.split(":", 1)[1]
        assert short != full
        _notes(svc)
        literal = {"label": "Function", "key": short, "properties": {"name": "literal_definition"}, "source": "test"}
        assert not mcp_server.upsert_nodes(svc, [literal]).startswith("ERROR")
        # The indexed function is now shown in full, so its displayed ID is no other node's.
        shown = _footer(mcp_server.get_context(svc, [f"Function:{full}"], hops=0))
        assert shown["included_node_ids"] == [f"Function:{full}"]
        assert "literal_definition" in mcp_server.get_context(svc, [f"Function:{short}"], hops=0)
        assert "Parse widget tokens" not in mcp_server.get_context(svc, [f"Function:{short}"], hops=0)
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "t", "to_label": "Function", "to_key": short}
        assert not mcp_server.upsert_nodes(svc, [_note("t", "ref")], [edge]).startswith("ERROR")
        assert _cypher(svc, "MATCH (n:Note)-[:NOTE_ON]->(f:Function) RETURN f.id") == [[short]]
        search = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=1)
        assert f"Function:{short} " not in search.rsplit("\n---\n", 1)[0].replace(f"Function:{full}", "")
    finally:
        svc.close()


def test_reference_from_an_earlier_snapshot_never_binds_to_a_replacement(tmp_path):
    """Two index snapshots whose repository keys share eight hex digits (synthetic)."""
    from unittest.mock import patch

    cached = None
    for letter in "ab":
        repo = tmp_path / letter / "pkg"
        repo.mkdir(parents=True)
        (repo / "mod.py").write_text(f'def shared():\n    """implementation {letter}"""\n    return 1\n')
        with patch("grag.ingest.code._repo_id", return_value="pkg-12345678" + letter * 56):
            svc = _service(tmp_path / letter, True, repo)
        try:
            full = _cypher(svc, "MATCH (f:Function) RETURN f.id")[0][0]
            if cached is None:
                cached = _footer(mcp_server.get_context(svc, [f"Function:{full}"], hops=0))
                continue
            _notes(svc)
            shown = cached["included_node_ids"][0]
            stale_canonical = _canonical(shown, cached[FOOTER_KEY])
            before = _state(svc)
            for ref in (shown, stale_canonical):
                out = mcp_server.get_context(svc, [ref], hops=0)
                assert "implementation b" not in out
                edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "t", "to_label": "Function",
                        "to_key": ref.split(":", 1)[1]}
                assert mcp_server.upsert_nodes(svc, [_note("t", "x")], [edge], operation_id=f"r-{ref}").startswith("ERROR")
                assert _state(svc) == before
            assert "ERROR" in mcp_server.get_context(svc, [shown], hops=0)[:5]
        finally:
            svc.close()


def test_retry_after_reindex_replays_or_refuses_without_rebinding(tmp_path, repos):
    from unittest.mock import patch

    svc = _service(tmp_path, True, repos[0])
    try:
        _notes(svc)
        full = _cypher(svc, "MATCH (f:Function) RETURN f.id")[0][0]
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n", "to_label": "Function", "to_key": full}
        payload = ([_note("n", "uses")], [edge])
        assert json.loads(mcp_server.upsert_nodes(svc, *payload, operation_id="op"))["edges"] == 1
        assert not mcp_server.ingest_code(svc, [str(repos[0])]).startswith("ERROR")  # same checkout
        assert json.loads(mcp_server.upsert_nodes(svc, *payload, operation_id="op"))["replayed"] is True
        with patch("grag.ingest.code._repo_id", return_value="pkg-" + "c" * 64):  # moved: a new identity
            assert not mcp_server.ingest_code(svc, [str(repos[1])]).startswith("ERROR")
        assert json.loads(mcp_server.upsert_nodes(svc, *payload, operation_id="op"))["replayed"] is True
        assert _cypher(svc, "MATCH (n:Note)-[:NOTE_ON]->(f:Function) RETURN f.id") == [[full]]
    finally:
        svc.close()


def test_custom_tables_named_like_code_tables_are_literal(tmp_path):
    """A graph without indexed code may define its own Function table; nothing is shortened
    or expanded there, alias-shaped keys included."""
    svc = _service(tmp_path, True)
    try:
        out = mcp_server.define_schema(svc, [{"name": "Function", "primary_key": "id", "properties": [{"name": "body"}]},
                                             {"name": "Note", "primary_key": "id", "properties": [{"name": "body"}]}],
                                       [{"name": "NOTE_ON", "from_label": "Note", "to_label": "Function"}])
        assert not out.startswith("ERROR"), out
        key = f"pkg-{A}:mod.py#f"
        nodes = [{"label": "Function", "key": key, "properties": {"body": "MINE"}, "source": "t"}, _note("n", "x")]
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n", "to_label": "Function", "to_key": key}
        assert not mcp_server.upsert_nodes(svc, nodes, [edge]).startswith("ERROR")
        read = mcp_server.get_context(svc, [f"Function:{key}"], hops=1)
        assert "MINE" in read and FOOTER_KEY not in _footer(read)
        assert _cypher(svc, "MATCH (n:Note)-[:NOTE_ON]->(f:Function) RETURN f.id") == [[key]]
    finally:
        svc.close()


def test_missing_full_ids_keep_the_normal_behaviour(tmp_path, repos):
    svc = _service(tmp_path, True, repos[0])
    try:
        full = _keys(svc)[0]
        missing = mcp_server.get_context(svc, [f"Function:{full}:mod.py#nope"], hops=0)
        assert not missing.startswith("ERROR") and _footer(missing)["included_node_ids"] == []
    finally:
        svc.close()


def test_paged_text_keeps_repository_keys_verbatim(tmp_path, repos):
    svc = _service(tmp_path, True, repos[0])
    try:
        full = _keys(svc)[0]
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


def test_audit_lists_v4_shadowed_literals_and_memory_edges(tmp_path, repos):
    """A V4-era graph: a literal Function keyed like the indexed one's alias, and an edge V4
    would have sent to the indexed twin. The audit lists both and changes nothing."""
    from compact_ids_audit import audit

    svc = _service(tmp_path, False, repos[0])
    db = svc.config.db_path
    try:
        full = _cypher(svc, "MATCH (f:Function) RETURN f.id")[0][0]
        short = aliases(_keys(svc))[full.split(":")[0]] + full[full.index(":"):]
        _notes(svc)
        literal = {"label": "Function", "key": short, "properties": {"name": "literal"}, "source": "t"}
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n", "to_label": "Function", "to_key": full}
        assert not mcp_server.upsert_nodes(svc, [literal, _note("n", "meant the literal")], [edge]).startswith("ERROR")
        before = _cypher(svc, "MATCH (a)-[e]->(b) RETURN a.id, b.id ORDER BY a.id, b.id")
    finally:
        svc.close()
    report = audit(db)
    assert report["v4_shadowed_literals"] == [{"literal": f"Function:{short}", "twin": f"Function:{full}",
                                               "twin_edges_from_memory": [{"type": "NOTE_ON", "other": "Note:n",
                                                                           "direction": "in"}]}]
    assert {"source": "Note:n", "type": "NOTE_ON", "target": f"Function:{full}"} in report["edges_from_memory_to_code"]
    assert report["changed"] is False
    svc = GragService(GragConfig(db_path=db))
    try:
        assert _cypher(svc, "MATCH (a)-[e]->(b) RETURN a.id, b.id ORDER BY a.id, b.id") == before
    finally:
        svc.close()
