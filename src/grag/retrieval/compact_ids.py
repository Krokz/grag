"""Experimental compact repository keys in MCP retrieval text (off by default).

Code IDs embed a repository key, ``<dir name>-<sha256 of the path>``, so every
code citation repeats 64 hex digits. With ``mcp_compact_ids`` on, the MCP text
replaces each full key with ``<dir name>-<shortest unique hex prefix, >= 8>``
and the footer carries an ``ids`` dictionary from each alias used back to the
full key. The packer measures the compacted text, so the budget pays for the
dictionary and gains whatever the shorter IDs free.

Input is resolved back before anything else sees it: MCP reads and writes
expand an alias to the one repository key it prefixes, and refuse an alias that
prefixes more than one. Stored data, receipts, REST and Python results always
use canonical IDs.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from grag.core.errors import ConflictError

MIN_HEX = 8
_FULL = re.compile(r"^(?P<name>.+)-(?P<hex>[0-9a-f]{64})$")

# Alias map for the response being packed on the MCP surface (full -> alias).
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


def compact(text: str, mapping: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Replace full keys with aliases; return the text and the aliases used."""
    used: dict[str, str] = {}
    for full, alias in mapping.items():
        if full in text:
            text = text.replace(full, alias)
            used[alias] = full
    return text, used


def _segment(name: str) -> re.Pattern[str]:
    # A key segment: at the start or after ':', ending at ':' or the end.
    return re.compile(rf"(?<![^:])({re.escape(name)})-([0-9a-f]{{{MIN_HEX},63}})(?![^:])")


def expand(value: str, keys: Iterable[str]) -> str:
    """Rewrite aliases in one ID or key to full repository keys.

    An exact existing key is never rewritten. An alias that prefixes several
    same-named keys is refused rather than guessed.
    """
    keys = set(keys)
    by_name: dict[str, list[str]] = defaultdict(list)
    for key in keys:
        if m := _FULL.match(key):
            by_name[m["name"]].append(m["hex"])
    for name, hexes in by_name.items():
        if f"{name}-" not in value:
            continue

        def repl(m: re.Match[str], name: str = name, hexes: list[str] = hexes) -> str:
            alias = f"{m[1]}-{m[2]}"
            if alias in keys:
                return alias
            matches = [h for h in hexes if h.startswith(m[2])]
            if len(matches) > 1:
                raise ConflictError(
                    f"Compact repository key {alias!r} matches {len(matches)} repositories.",
                    code="ambiguous_compact_id",
                    hint="Use the full key from the response footer's 'ids' dictionary.",
                )
            return f"{name}-{matches[0]}" if matches else alias

        value = _segment(name).sub(repl, value)
    return value


def expand_node_id(node_id: str, keys: Iterable[str]) -> str:
    label, sep, key = node_id.partition(":")
    return f"{label}{sep}{expand(key, keys)}" if sep else node_id
