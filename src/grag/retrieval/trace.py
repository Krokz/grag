"""Opt-in, local retrieval diagnostics: what each search stage kept and dropped.

Nothing here changes a search reply. A trace records node IDs, labels, scores,
ranks and per-stage latency; it never records the query text (only its SHA-256
and length) or any node property. Enable it in one of two ways:

* in-process: ``with retrieval_trace() as traces: ...`` collects one dict per
  search into ``traces`` (used by the evaluation harnesses);
* by environment: ``GRAG_RETRIEVAL_TRACE=/path/file.jsonl`` appends one JSON
  line per search. Unset (the default), searches pay one context-variable read.

``diagnose`` assigns a lost target to the first stage that dropped it.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_ACTIVE: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar("grag_retrieval_trace", default=None)
ENV = "GRAG_RETRIEVAL_TRACE"
DOC_LABELS = frozenset({"Document", "Section", "Chunk"})
MAX_LIST = 256  # bound each recorded list; traces stay small even for wide searches

# First failing stage, in pipeline order. Push stages apply to brief delivery.
STAGES = (
    "unavailable",
    "lifecycle_suppressed",
    "missing_candidate",
    "label_cap",
    "displaced_by_docs",
    "poor_ordering",
    "truncation",
    "gate_abstention",
    "already_delivered",
    "delivered",
)


@contextmanager
def retrieval_trace() -> Iterator[list[dict]]:
    """Collect a trace dict for every search run in this context."""
    sink: list[dict] = []
    token = _ACTIVE.set(sink)
    try:
        yield sink
    finally:
        _ACTIVE.reset(token)


class Recorder:
    """Per-search trace builder. A no-op when tracing is off."""

    def __init__(self, query: str, **request: Any) -> None:
        sink = _ACTIVE.get()
        path = os.environ.get(ENV) if sink is None else None
        self.enabled = sink is not None or bool(path)
        self._sink, self._path = sink, path
        self._clock = time.perf_counter()
        self.data: dict[str, Any] = {}
        if self.enabled:
            self.data = {
                "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
                "query_chars": len(query),
                "request": request,
                "latency_ms": {},
            }

    def lap(self, stage: str) -> None:
        if self.enabled:
            now = time.perf_counter()
            self.data["latency_ms"][stage] = round((now - self._clock) * 1000, 3)
            self._clock = now

    def scored(self, key: str, items: Iterable[Any]) -> None:
        if self.enabled:
            self.data[key] = [
                [s.node.id, s.node.label, round(float(s.score), 6), rank]
                for rank, s in enumerate(list(items)[:MAX_LIST], start=1)
            ]

    def ids(self, key: str, items: Iterable[str]) -> None:
        if self.enabled:
            self.data[key] = sorted(items)[:MAX_LIST]

    def set(self, key: str, value: Any) -> None:
        if self.enabled:
            self.data[key] = value

    def finish(self) -> None:
        if not self.enabled:
            return
        if self._sink is not None:
            self._sink.append(self.data)
        elif self._path:
            try:
                with Path(self._path).open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(self.data, ensure_ascii=False, sort_keys=True) + "\n")
            except OSError:
                pass  # diagnostics never fail a search


def diagnose(trace: dict | None, is_target: Callable[[str], bool], *, top_k: int = 8) -> str:
    """The first stage at which every target was lost, or "delivered".

    ``is_target`` judges a node ID. A trace from a failed search (or none at all)
    is "unavailable". Push decisions, when present under ``trace["push"]``, are
    judged after the retrieval stages.
    """
    if not trace or trace.get("error"):
        return "unavailable"

    def ids(key: str) -> list[str]:
        return [row[0] if isinstance(row, list) else row for row in trace.get(key, [])]

    candidates = set(ids("fts")) | set(ids("vector"))
    hit = any(is_target(i) for i in candidates)
    prepack = ids("prepack")
    if not hit and not any(is_target(i) for i in prepack):
        if any(is_target(i) for i in ids("excluded")):
            return "lifecycle_suppressed"
        return "missing_candidate"
    if not any(is_target(i) for i in prepack):
        fused = trace.get("fused", [])
        first = next((row for row in fused if is_target(row[0])), None)
        if first is not None and first[3] <= top_k:
            return "label_cap"  # ranked within top_k, deferred by the per-label cap
        ahead = fused[: (first[3] - 1) if first else len(fused)][:top_k]
        if ahead and sum(row[1] in DOC_LABELS for row in ahead) * 2 >= len(ahead):
            return "displaced_by_docs"
        return "poor_ordering"
    if not any(is_target(i) for i in ids("packed")):
        return "truncation"
    push = trace.get("push")
    if push:
        if push.get("already_delivered") and any(is_target(i) for i in push["already_delivered"]):
            return "already_delivered"
        if not any(is_target(i) for i in push.get("delivered", [])):
            return "gate_abstention"
    return "delivered"
