"""Experimental MCP compact repository keys (GragConfig.mcp_compact_ids)."""

from __future__ import annotations

import json
import re

import pytest

from grag.config import GragConfig
from grag.core.errors import ConflictError
from grag.core.serialize import estimate_tokens
from grag.mcp_server import server as mcp_server
from grag.retrieval.compact_ids import aliases, compact, expand, expand_node_id
from grag.service import GragService

FULL_KEY = re.compile(r"-[0-9a-f]{64}(?![0-9a-f])")
A = "a" * 8
NOTE_TABLES = [{"name": "Note", "primary_key": "id", "properties": [{"name": "body"}]}]
NOTE_RELS = [{"name": "NOTE_ON", "from_label": "Note", "to_label": "Function"}]


def _key(name: str, hexes: str) -> str:
    return f"{name}-{hexes.ljust(64, '0')}"


# --- pure functions -----------------------------------------------------------


def test_aliases_shortest_unique_prefix_per_name():
    k1, k2 = _key("pkg", A + "1"), _key("pkg", A + "2")
    k3 = _key("other", A + "1")
    out = aliases([k1, k2, k3])
    # Same name, shared 8-hex prefix: lengthen until they differ.
    assert out[k1] == "pkg-" + A + "1" and out[k2] == "pkg-" + A + "2"
    # Different names never collide, so 8 digits are enough.
    assert out[k3] == "other-" + A
    # Legacy keys (not name-<64 hex>) are left alone.
    assert "legacy" not in aliases(["legacy"])


def test_alias_never_equals_an_existing_key():
    full = _key("pkg", "1234abcd")
    legacy = "pkg-1234abcd"
    assert aliases([full, legacy])[full] == "pkg-1234abcd0"


def test_expand_round_trip_and_refusals():
    k1, k2 = _key("pkg", A + "1"), _key("pkg", A + "2")
    keys = [k1, k2]
    for full, alias in aliases(keys).items():
        assert expand_node_id(f"Function:{alias}:m.py#f", keys) == f"Function:{full}:m.py#f"
        assert expand(f"{alias}:m.py#f", keys) == f"{full}:m.py#f"
    # Full keys and unknown text pass through unchanged.
    assert expand(f"{k1}:m.py#f", keys) == f"{k1}:m.py#f"
    assert expand("pkg-notakey:m.py", keys) == "pkg-notakey:m.py"
    # Within a longer segment (not a whole key) nothing is rewritten.
    assert expand(f"xpkg-{A}:m.py", keys) == f"xpkg-{A}:m.py"
    with pytest.raises(ConflictError) as err:
        expand(f"pkg-{A}:m.py#f", keys)
    assert err.value.code == "ambiguous_compact_id"
    # An exact legacy key wins over prefix expansion.
    assert expand("pkg-1234abcd:x", [_key("pkg", "1234abcd"), "pkg-1234abcd"]) == "pkg-1234abcd:x"


def test_compact_reports_aliases_used():
    k = _key("pkg", A)
    text, used = compact(f"Function:{k}:m.py#f and {k}", {k: f"pkg-{A}"})
    assert text == f"Function:pkg-{A}:m.py#f and pkg-{A}"
    assert used == {f"pkg-{A}": k}


# --- through the MCP tools ----------------------------------------------------


def _repo(root, name: str, body: str):
    pkg = root / name
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text(body, encoding="utf-8")
    return pkg


@pytest.fixture()
def two_repos(tmp_path):
    a = _repo(tmp_path / "one", "pkg", 'def shared_helper(x):\n    """Parse widget tokens."""\n    return x\n')
    b = _repo(tmp_path / "two", "pkg", 'def other_helper(y):\n    """Parse widget tokens too."""\n    return y\n')
    return a, b


def _service(tmp_path, compact_ids: bool) -> GragService:
    return GragService(GragConfig(db_path=tmp_path / f"c{int(compact_ids)}.lbdb", mcp_compact_ids=compact_ids))


def _ingest(svc: GragService, *paths) -> None:
    for p in paths:
        out = mcp_server.ingest_code(svc, [str(p)])
        assert not out.startswith("ERROR"), out


def _footer(text: str) -> dict:
    return json.loads(text.rsplit("\n---\n", 1)[-1])


def test_off_by_default_text_is_canonical(tmp_path, two_repos):
    assert GragConfig().mcp_compact_ids is False
    svc = _service(tmp_path, False)
    try:
        _ingest(svc, *two_repos)
        text = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=0)
        assert FULL_KEY.search(text)
        assert "ids" not in _footer(text)
        assert svc.compact_repo_keys() == []
    finally:
        svc.close()


def test_search_compacts_every_key_and_measures_the_text(tmp_path, two_repos):
    from grag.core.types import SearchRequest
    from grag.retrieval.packing import mcp_retrieval_text

    svc = _service(tmp_path, True)
    try:
        _ingest(svc, *two_repos)
        text = mcp_server.search_knowledge(svc, "parse widget tokens", top_k=4, hops=1)
        footer = _footer(text)
        ids = footer["ids"]
        # Both same-named repositories appear, each under its own alias.
        assert len(ids) == 2 and len(set(ids.values())) == 2
        body = text.rsplit("\n---\n", 1)[0] + json.dumps({k: v for k, v in footer.items() if k != "ids"})
        assert not FULL_KEY.search(body), "a full key survived outside the dictionary"
        for alias, full in ids.items():
            assert full.startswith(alias) and len(alias) < len(full)
        # Every seed ID in the footer resolves to a canonical stored node.
        keys = svc.compact_repo_keys()
        for seed in footer["seeds"]:
            canonical = expand_node_id(seed["id"], keys)
            rows = json.loads(mcp_server.cypher_query(svc, f"MATCH (n) WHERE n.id = '{canonical.split(':', 1)[1]}' RETURN count(n)"))
            assert rows["rows"] == [[1]], canonical
        # The reported estimate is the measured compacted reply, dictionary included.
        resp = svc.search_knowledge(SearchRequest(query="parse widget tokens", top_k=4, hops=1), surface="mcp")
        assert mcp_retrieval_text(resp) == text
        assert resp.response_token_estimate == estimate_tokens(text)
        # REST/Python results stay canonical.
        rest = svc.search_knowledge(SearchRequest(query="parse widget tokens", top_k=4, hops=1))
        assert not rest.id_aliases and all(FULL_KEY.search(s.node.id) for s in rest.seeds)
    finally:
        svc.close()


def test_follow_up_read_and_write_with_compact_ids(tmp_path, two_repos):
    svc = _service(tmp_path, True)
    try:
        _ingest(svc, *two_repos)
        text = mcp_server.search_knowledge(svc, "shared_helper", top_k=4, hops=0)
        footer = _footer(text)
        seed = next(s["id"] for s in footer["seeds"] if s["id"].endswith("#shared_helper"))
        full = expand_node_id(seed, svc.compact_repo_keys())
        assert FULL_KEY.search(full) and full != seed

        # Reading by the alias and by the full ID returns the same reply.
        by_alias = mcp_server.get_context(svc, [seed], hops=0)
        by_full = mcp_server.get_context(svc, [full], hops=0)
        assert not by_alias.startswith("ERROR"), by_alias
        assert by_alias == by_full
        assert _footer(by_alias)["included_node_ids"] == [seed]

        # A write through an alias stores the canonical endpoint, and the same
        # operation retried with the full key replays (one canonical digest).
        assert not mcp_server.define_schema(svc, NOTE_TABLES, NOTE_RELS).startswith("ERROR")
        func_key = seed.split(":", 1)[1]
        edge = {"type": "NOTE_ON", "from_label": "Note", "from_key": "n1", "to_label": "Function", "to_key": func_key}
        node = {"label": "Note", "key": "n1", "properties": {"body": "uses tokens"}, "source": "test"}
        first = json.loads(mcp_server.upsert_nodes(svc, [node], [edge], operation_id="op-compact"))
        assert first["edges"] == 1 and not first["replayed"]
        retry = json.loads(mcp_server.upsert_nodes(
            svc, [node], [{**edge, "to_key": full.split(":", 1)[1]}], operation_id="op-compact",
        ))
        assert retry["replayed"] is True
        rows = json.loads(mcp_server.cypher_query(svc, "MATCH (:Note)-[:NOTE_ON]->(f:Function) RETURN f.id"))
        assert rows["rows"] == [[full.split(":", 1)[1]]]
    finally:
        svc.close()


def test_ambiguous_alias_is_refused_on_input(tmp_path):
    svc = _service(tmp_path, True)
    try:
        keys = [_key("pkg", A + "1"), _key("pkg", A + "2")]
        svc.compact_repo_keys = lambda: keys  # type: ignore[method-assign]
        out = mcp_server.get_context(svc, [f"Function:pkg-{A}:mod.py#f"], hops=0)
        assert out.startswith("ERROR") and "ambiguous_compact_id" in out
    finally:
        svc.close()
