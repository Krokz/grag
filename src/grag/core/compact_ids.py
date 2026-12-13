"""Experimental compact repository keys in MCP retrieval text (off by default).

Code IDs embed a repository key, ``<dir name>-<sha256 of the path>``, so every
code citation repeats 64 hex digits. With ``mcp_compact_ids`` on, the MCP
renderer formats the repository slot of code IDs, and only that slot, as
``<dir name>-<shortest unique hex prefix, >= 8>``. The footer's
``repo_aliases_v1`` maps every alias used back to its full key.

Identity is structural, never textual:

* Only IDs of the code labels that ``grag ingest-code`` owns have a repository
  slot: the whole key of a ``Repo``, and the part before the first ``:`` of the
  other code labels' keys. Keys of every other label, property values, text,
  paths, excerpts, offsets, hashes and source strings are rendered as stored,
  even when they contain a repository key or look like an alias.
* Input expansion uses the same slots: MCP ``get_context`` IDs and each edge
  endpoint whose label is a code label. An exact existing key always wins. An
  alias that prefixes no current repository (stale: reindexed, moved or deleted)
  or several (ambiguous) is refused before anything is read or written.
* Stored data, receipts, Cypher, REST, CLI and Python stay canonical.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from grag.core.errors import ConflictError, NotFoundError

MIN_HEX = 8
FOOTER_KEY = "repo_aliases_v1"
# Node tables whose IDs embed a repository key (grag.ingest.code._CODE_NODE_TABLES).
CODE_LABELS = frozenset({"Repo", "Module", "Class", "Function", "Constant", "TerraformModuleCall"})
_FULL = re.compile(r"^(?P<name>.+)-(?P<hex>[0-9a-f]{64})$")
_ALIAS = re.compile(rf"^(?P<name>.+)-(?P<hex>[0-9a-f]{{{MIN_HEX},63}})$")

# Full key -> alias for the response being packed on the MCP surface.
_ACTIVE: ContextVar[dict[str, str] | None] = ContextVar("grag_compact_ids", default=None)


def repo_keys(engine: Any) -> list[str]:
    """Every Repo key in the graph; empty when no code was ingested."""
    tables = {row[0] for row in engine.execute("CALL SHOW_TABLES() RETURN name").rows}
    if "Repo" not in tables:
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
def active(mapping: dict[str, str] | None) -> Iterator[None]:
    token = _ACTIVE.set(mapping or None)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current() -> dict[str, str]:
    return dict(_ACTIVE.get() or {})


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


def display(node_id: str, mapping: dict[str, str] | None = None) -> str:
    """The node ID as the MCP text shows it: only a code ID's repository slot changes."""
    mapping = _ACTIVE.get() if mapping is None else mapping
    if not mapping:
        return node_id
    label, sep, key = node_id.partition(":")
    slot = _split(label, key) if sep else None
    if slot is None or slot[0] not in mapping:
        return node_id
    return f"{label}:{mapping[slot[0]]}{slot[1]}"


def resolve_key(label: str, key: Any, keys: Iterable[str]) -> Any:
    """Expand an alias in the repository slot of one code key; anything else unchanged."""
    if not isinstance(key, str):
        return key
    slot = _split(label, key)
    if slot is None:
        return key
    repo, rest = slot
    keys = set(keys)
    if repo in keys or _FULL.match(repo):
        return key
    m = _ALIAS.match(repo)
    if not m:
        return key
    matches = sorted(k for k in keys if (f := _FULL.match(k)) and f["name"] == m["name"] and f["hex"].startswith(m["hex"]))
    if len(matches) > 1:
        raise ConflictError(
            f"Compact repository key {repo!r} in {label}:{key} matches {len(matches)} repositories.",
            code="ambiguous_compact_id",
            hint=f"Use the full key from the reply's {FOOTER_KEY} dictionary.",
        )
    if not matches:
        raise NotFoundError(
            f"Compact repository key {repo!r} in {label}:{key} matches no indexed repository "
            "(it was reindexed, moved or deleted since that reply).",
            hint="Search again for current IDs, or use the full key.",
        )
    return f"{matches[0]}{rest}"


def resolve_node_id(node_id: str, keys: Iterable[str]) -> str:
    label, sep, key = node_id.partition(":")
    return f"{label}:{resolve_key(label, key, keys)}" if sep else node_id
