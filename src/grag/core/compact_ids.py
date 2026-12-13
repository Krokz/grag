"""Experimental compact repository keys in MCP retrieval text (off by default).

Code IDs embed a repository key, ``<dir name>-<sha256 of the path>``, so every
code citation repeats 64 hex digits. With ``mcp_compact_ids`` on, the MCP
renderer formats the repository slot of code IDs, and only that slot, as
``<dir name>-<shortest unique hex prefix, >= 8>``. The footer's
``repo_aliases_v1`` maps every alias used back to its full key.

Aliases are for display only. Input is never reinterpreted:

* Only IDs of the code labels that ``grag ingest-code`` owns have a repository
  slot: the whole key of a ``Repo``, and the part before the first ``:`` of the
  other code labels' keys. Keys of every other label, property values, text,
  paths, excerpts, offsets, hashes and source strings are rendered as stored.
* Every ID a caller sends (``get_context``, node keys, edge endpoints) is taken
  literally, whatever its label or shape. A shortened ID that is not itself an
  existing key is simply not found; the error says aliases are display-only and
  how to expand one with the footer map. Nothing is guessed, so an alias can
  never bind to a different repository later (reindex, move, a shared prefix),
  and a genuine literal key that looks short is always itself.
* A displayed alias never equals an existing node key of the same label: such a
  node's ID is shown in full instead, so copying an ID from a reply can never
  silently read or link another node.
* Stored data, receipts, Cypher, REST, CLI and Python stay canonical.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

MIN_HEX = 8
FOOTER_KEY = "repo_aliases_v1"
# Node tables whose IDs embed a repository key (grag.ingest.code._CODE_NODE_TABLES).
CODE_LABELS = frozenset({"Repo", "Module", "Class", "Function", "Constant", "TerraformModuleCall"})
_FULL = re.compile(r"^(?P<name>.+)-(?P<hex>[0-9a-f]{64})$")
_ALIAS = re.compile(rf"^(?P<name>.+)-(?P<hex>[0-9a-f]{{{MIN_HEX},63}})$")

# Display-only mapping entry: this full node ID is shown in full (its alias form exists).
_SHOW_FULL = ""


@dataclass
class _State:
    """Per MCP response: full repository key -> alias, plus full node ID -> _SHOW_FULL for
    nodes whose alias form is itself an existing key of the same label."""
    mapping: dict[str, str]
    engine: Any = None
    tables: frozenset[str] = frozenset()
    checked: set[str] = field(default_factory=set)


_ACTIVE: ContextVar[_State | None] = ContextVar("grag_compact_ids", default=None)


def _tables(engine: Any) -> frozenset[str]:
    return frozenset(str(row[0]) for row in engine.execute("CALL SHOW_TABLES() RETURN name").rows)


def repo_keys(engine: Any, tables: frozenset[str] | None = None) -> list[str]:
    """Every Repo key in the graph; empty when no code was ingested."""
    if "Repo" not in (_tables(engine) if tables is None else tables):
        return []
    return [str(row[0]) for row in engine.execute("MATCH (r:Repo) RETURN r.id").rows]


def aliases(keys: Iterable[str]) -> dict[str, str]:
    """Full key -> shortest alias that prefixes no other same-named key.

    Keys that are not ``name-<64 hex>`` (legacy or hand-made) stay as they are.
    An alias never equals an existing key, so exact lookups always win.
    """
    keys = set(keys)
    groups: dict[str, list[str]] = defaultdict(list)
    for key in keys:
        if m := _FULL.match(key):
            groups[m["name"]].append(m["hex"])
    out: dict[str, str] = {}
    for name, hexes in groups.items():
        ordered = sorted(hexes)
        for i, h in enumerate(ordered):
            shared = 0
            for j in (i - 1, i + 1):
                if 0 <= j < len(ordered):
                    other = ordered[j]
                    n = 0
                    while n < 64 and h[n] == other[n]:
                        n += 1
                    shared = max(shared, n)
            length = max(MIN_HEX, shared + 1)
            while length < 64 and f"{name}-{h[:length]}" in keys:
                length += 1
            if length < 64:
                out[f"{name}-{h}"] = f"{name}-{h[:length]}"
    return out


@contextmanager
def active(mapping: dict[str, str] | None, engine: Any = None, tables: Iterable[str] = ()) -> Iterator[None]:
    token = _ACTIVE.set(_State(dict(mapping), engine, frozenset(tables)) if mapping else None)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


@contextmanager
def activate(engine: Any) -> Iterator[None]:
    """Compact display for one MCP response over `engine`'s current repositories."""
    tables = _tables(engine)
    with active(aliases(repo_keys(engine, tables)), engine, tables):
        yield


def current() -> dict[str, str]:
    state = _ACTIVE.get()
    return dict(state.mapping) if state else {}


def _split(label: str, key: str) -> tuple[str, str] | None:
    """(repository slot, remainder including its ':') of a code key, else None."""
    if label not in CODE_LABELS:
        return None
    if label == "Repo":
        return key, ""
    repo, sep, rest = key.partition(":")
    return (repo, sep + rest) if sep and repo else None


def repo_of(node_id: str) -> str | None:
    label, sep, key = node_id.partition(":")
    slot = _split(label, key) if sep else None
    return slot[0] if slot else None


def _alias_form(node_id: str, mapping: dict[str, str]) -> str | None:
    label, sep, key = node_id.partition(":")
    slot = _split(label, key) if sep else None
    if slot is None or not mapping.get(slot[0]):
        return None
    return f"{label}:{mapping[slot[0]]}{slot[1]}"


def prepare(node_ids: Iterable[str]) -> None:
    """Check, in one query per label, whether the alias form of any of these IDs is itself
    an existing key; such IDs are then displayed in full. Rendering calls this first."""
    state = _ACTIVE.get()
    if state is None or state.engine is None:
        return
    todo: dict[str, dict[str, str]] = defaultdict(dict)
    for node_id in node_ids:
        if node_id in state.checked:
            continue
        state.checked.add(node_id)
        form = _alias_form(node_id, state.mapping)
        label, _, key = (form or "").partition(":")
        # aliases() already keeps a Repo alias distinct from every Repo key.
        if form and label != "Repo" and label in state.tables:
            todo[label][key] = node_id
    for label, keys in todo.items():
        rows = state.engine.execute(f"MATCH (n:{label}) WHERE n.id IN $keys RETURN n.id", {"keys": list(keys)}).rows
        for (key,) in rows:
            state.mapping[keys[str(key)]] = _SHOW_FULL


def display(node_id: str, mapping: dict[str, str] | None = None) -> str:
    """The node ID as the MCP text shows it: only a code ID's repository slot changes, and
    never into an existing key."""
    if mapping is None:
        state = _ACTIVE.get()
        if state is None:
            return node_id
        prepare([node_id])
        mapping = state.mapping
    if not mapping or mapping.get(node_id) == _SHOW_FULL:
        return node_id
    return _alias_form(node_id, mapping) or node_id


def looks_shortened(node_id: str) -> bool:
    """For error messages only: the repository slot has the shape of a display alias."""
    label, sep, key = node_id.partition(":")
    slot = _split(label, key) if sep else None
    return bool(slot and _ALIAS.match(slot[0]) and not _FULL.match(slot[0]))


DISPLAY_ONLY_HINT = (
    f"IDs in compact replies are display-only: a code ID's repository part may be shortened. "
    f"Pass the canonical ID, replacing the shortened repository part with its full key from "
    f"that reply's {FOOTER_KEY} map, or search again for current IDs."
)
