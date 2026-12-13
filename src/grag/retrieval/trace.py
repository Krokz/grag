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
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_ACTIVE: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar("grag_retrieval_trace", default=None)
_LAST: contextvars.ContextVar[str | None] = contextvars.ContextVar("grag_retrieval_trace_last", default=None)
ENV = "GRAG_RETRIEVAL_TRACE"
DOC_LABELS = frozenset({"Document", "Section", "Chunk"})
MAX_LIST = 256  # bound each recorded list; traces stay small even for wide searches

# Outcomes, in pipeline order. A search trace observes retrieval only: "packed"
# means the target is in the packed reply, not that an agent read or cited it.
# Push outcomes (gate_abstention, already_delivered, delivered) are reported only
# when a correlated hook outcome was attached to the trace (record_push_outcome).
STAGES = (
    "unavailable",          # no trace, or the search failed
    "indeterminate",        # a list the verdict depends on was sampled without the target
    "lifecycle_suppressed",  # matched, but excluded by the current-evidence policy
    "missing_candidate",    # not retrieved, and not reachable from any candidate within the hops
    "seed_selection",       # not retrieved, but reachable from a candidate that was not selected
    "not_reached",          # not retrieved and not expanded; reachability was not checked
    "label_cap",            # ranked within top_k, deferred by the per-label cap
    "not_selected",         # retrieved, ranked below the selected seeds
    "truncation",           # in the pre-pack subgraph, dropped by the budgeted packer
    "packed",               # in the packed reply
    "gate_abstention",
    "already_delivered",
    "delivered",            # injected by a push hook (correlated outcome)
)
# Not a stage: a candidate ranked below the seeds with mostly documents ahead of
# it. Reported beside "not_selected" as a hypothesis, to be tested by a paired run.
DOCS_AHEAD = "docs_ahead"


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

    def _total(self, key: str, total: int) -> None:
        self.data.setdefault("totals", {})[key] = total
        self.data.setdefault("complete", {})[key] = total <= MAX_LIST

    def scored(self, key: str, items: Iterable[Any]) -> None:
        """Keep rank order (the first MAX_LIST), with the full count."""
        if self.enabled:
            rows = list(items)
            self.data[key] = [
                [s.node.id, s.node.label, round(float(s.score), 6), rank]
                for rank, s in enumerate(rows[:MAX_LIST], start=1)
            ]
            self._total(key, len(rows))

    def ids(self, key: str, items: Iterable[str], *, first: Iterable[str] = ()) -> None:
        """Keep `first` (e.g. the seeds) then the rest in their given order, bounded,
        with the full count; never re-sorted, so a sample cannot drop what matters."""
        if self.enabled:
            ordered = list(dict.fromkeys([*first, *items]))
            self.data[key] = ordered[:MAX_LIST]
            self._total(key, len(ordered))

    def set(self, key: str, value: Any) -> None:
        if self.enabled:
            self.data[key] = value

    def finish(self) -> None:
        if not self.enabled:
            return
        self.data["trace_id"] = uuid.uuid4().hex
        _LAST.set(self.data["trace_id"])
        if self._sink is not None:
            self._sink.append(self.data)
        elif self._path:
            try:
                with Path(self._path).open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(self.data, ensure_ascii=False, sort_keys=True) + "\n")
            except OSError:
                pass  # diagnostics never fail a search


def forget_last() -> None:
    """Start a correlation window: no earlier search can be mistaken for the next one."""
    _LAST.set(None)


def last_trace_id() -> str | None:
    """The trace ID of the last search finished in this context, if it was traced."""
    return _LAST.get()


def record_push_outcome(*, delivered: Iterable[str], already_delivered: Iterable[str] = (),
                        considered: Iterable[str] = (), trace_id: str | None = None) -> None:
    """Attach a push hook's decision to the search trace it was based on (`trace_id`, or
    the last one finished in this context). No-op when tracing is off. Node IDs only."""
    trace_id = trace_id or _LAST.get()
    if trace_id is None:
        return
    outcome = {"delivered": list(delivered), "already_delivered": list(already_delivered),
               "considered": list(considered)[:MAX_LIST]}
    sink = _ACTIVE.get()
    if sink is not None:
        for record in reversed(sink):
            if record.get("trace_id") == trace_id:
                record["push"] = outcome
                return
        return
    path = os.environ.get(ENV)
    if path:
        try:
            with Path(path).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"trace_id": trace_id, "push": outcome}, sort_keys=True) + "\n")
        except OSError:
            pass


def explain(trace: dict | None, is_target: Callable[[str], bool], *, top_k: int | None = None,
            reachable: Callable[[], Any] | None = None) -> dict[str, Any]:
    """The outcome for a target set, with the evidence it rests on.

    Checks the packed reply first, then walks back. A verdict that would rest on a
    sampled list not containing the target is "indeterminate". ``top_k`` defaults to
    the request's own. ``reachable`` (optional) answers whether a target is within the
    search's hops of a retrieved candidate that was not selected (a truthy dict
    describing the path is kept under "via"); without it a target that was never
    retrieved is "not_reached" rather than a guessed cause.
    """
    if not trace or trace.get("error"):
        return {"stage": "unavailable"}
    complete = trace.get("complete", {})
    top_k = top_k if top_k is not None else (trace.get("request") or {}).get("top_k", 8)

    def ids(key: str) -> list[str]:
        return [row[0] if isinstance(row, list) else row for row in trace.get(key, [])]

    def has(key: str) -> bool:
        return any(is_target(i) for i in ids(key))

    def whole(key: str) -> bool:
        return complete.get(key, True)  # traces before totals were recorded lists unsampled

    if has("packed"):
        push = trace.get("push")
        if push is None:
            return {"stage": "packed"}
        if not any(is_target(i) for i in push.get("delivered", [])):
            already = any(is_target(i) for i in push.get("already_delivered", []))
            return {"stage": "already_delivered" if already else "gate_abstention"}
        return {"stage": "delivered"}
    if not whole("packed"):
        return {"stage": "indeterminate", "missing": "packed"}
    if has("prepack"):
        return {"stage": "truncation"}
    if not whole("prepack"):
        return {"stage": "indeterminate", "missing": "prepack"}
    if has("fts") or has("vector") or has("fused"):
        fused = trace.get("fused", [])
        first = next((row for row in fused if is_target(row[0])), None)
        if first is None:
            return {"stage": "indeterminate", "missing": "fused"} if not whole("fused") else {"stage": "not_selected"}
        if first[3] <= top_k:
            return {"stage": "label_cap", "rank": first[3]}
        ahead = fused[: first[3] - 1][:top_k]
        result: dict[str, Any] = {"stage": "not_selected", "rank": first[3]}
        if ahead and sum(row[1] in DOC_LABELS for row in ahead) * 2 >= len(ahead):
            result["hypothesis"] = DOCS_AHEAD
        return result
    if not (whole("fts") and whole("vector")):
        return {"stage": "indeterminate", "missing": "candidates"}
    if has("excluded"):
        return {"stage": "lifecycle_suppressed"}
    if not whole("excluded"):
        return {"stage": "indeterminate", "missing": "excluded"}
    if reachable is None:
        return {"stage": "not_reached"}
    found = reachable()
    if not found:
        return {"stage": "missing_candidate"}
    return {"stage": "seed_selection", **({"via": found} if isinstance(found, dict) else {})}


def diagnose(trace: dict | None, is_target: Callable[[str], bool], *, top_k: int | None = None,
             reachable: Callable[[], Any] | None = None) -> str:
    """The stage name from explain()."""
    return str(explain(trace, is_target, top_k=top_k, reachable=reachable)["stage"])
