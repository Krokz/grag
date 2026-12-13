"""One budget and completeness policy for Python, REST, and MCP retrieval."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import unicodedata
from collections import deque
from typing import Literal, TypeVar

from grag.core.errors import ConfigurationError, NotFoundError, SchemaError
from grag.core.limits import MAX_TOKEN_BUDGET, charge, check_size
from grag.core.serialize import current_token_estimator, estimate_tokens, pack_context
from grag.core.types import (
    MIN_RETRIEVAL_BUDGET,
    PROVENANCE_SOURCE,
    VECTOR_PROPS,
    ContextRequest,
    ContextResponse,
    EvidenceMode,
    FreshnessReport,
    NodeRecord,
    PackedContext,
    ScoredNode,
    SearchResponse,
    Subgraph,
    TextExcerpt,
    TextPage,
)

Response = TypeVar("Response", SearchResponse, ContextResponse)

# The transport a response is packed for. "rest" preserves the historical
# contract (budget bounds the larger of the JSON payload and the MCP text);
# "mcp" measures only the text the MCP caller actually receives, so evidence
# is packed against the size the agent will see.
Surface = Literal["rest", "mcp"]


def _qualify(subgraph: Subgraph) -> Subgraph:
    from grag.core.evidence import exclusion_reason

    now = dt.datetime.now(dt.timezone.utc)
    nodes = []
    for node in subgraph.nodes:
        reason = exclusion_reason(node, now)
        nodes.append(node.model_copy(update={"properties": {**node.properties, "_evidence_visibility": reason}}) if reason else node)
    return Subgraph(nodes=nodes, edges=subgraph.edges)


def _with_revisions(subgraph: Subgraph) -> Subgraph:
    """Attach the guard token to every packed node, so an ordinary read is
    sufficient for a guarded correction without a Cypher detour.

    The token reconstructs the guard's input exactly: content_revision excludes
    storage internals (_ID), vectors and nulls, so hashing the exposed
    properties plus the label matches the raw stored row. Derived qualifiers
    added later (_evidence_visibility, _history_revision) are not hashed.
    """
    from grag.core.revisions import content_revision

    return Subgraph(
        nodes=[
            node.model_copy(update={"properties": {
                **node.properties,
                "_revision": content_revision({"_LABEL": node.label, **node.properties}),
            }})
            for node in subgraph.nodes
        ],
        edges=subgraph.edges,
    )

def _with_source_changes(subgraph: Subgraph) -> Subgraph:
    """Report cited files that changed since a tracked record was written.

    Apply after _with_revisions: the derived qualifier is never part of the guard
    token. Only files named in the record's source are checked, so an absent
    qualifier never proves the claim is current. The stored anchors are dropped.
    Cited files are rehashed on every read, once per distinct path per call.
    """
    from grag.core.source_anchors import ANCHOR_PROP, CHANGED_PROP, changed_sources

    seen: dict[str, str | None] = {}
    nodes = []
    for node in subgraph.nodes:
        if ANCHOR_PROP not in node.properties:
            nodes.append(node)
            continue
        props = {k: v for k, v in node.properties.items() if k != ANCHOR_PROP}
        if changed := changed_sources(node.properties[ANCHOR_PROP], seen):
            props[CHANGED_PROP] = changed
        nodes.append(node.model_copy(update={"properties": props}))
    return Subgraph(nodes=nodes, edges=subgraph.edges)

_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")
_QUERY_FILLER = frozenset(["a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "how", "i", "in", "is", "it", "of", "on", "or", "should", "that", "the", "this", "to", "was", "what", "when", "where", "which", "who", "why", "will", "with"])


def _terms(text: str) -> set[str]:
    charge("lexical_bytes", len(text.encode("utf-8")))
    tokens = _WORDS.findall(unicodedata.normalize("NFKC", text).casefold())
    charge("lexical_terms", len(tokens))
    return set(tokens) - _QUERY_FILLER


# At most this many directly connected neighbors get a compact citation before
# seed prose is filled; each must add query terms the seeds do not already cover.
RESERVE_LIMIT = 3
MIN_RESERVE_GAIN = 0.5


def _evidence_terms(node: NodeRecord, cache: dict[str, set[str]] | None = None) -> set[str]:
    """Query-comparable terms of a node's own text; ``cache`` avoids charging twice."""
    if cache is not None and node.id in cache:
        return cache[node.id]
    terms = _terms("\n".join(v for k, v in node.properties.items()
                            if not k.startswith("_") and k not in {"id", "path", "meta"}
                            and k not in VECTOR_PROPS and isinstance(v, str)))
    if cache is not None:
        cache[node.id] = terms
    return terms


def _overlap(query_terms: set[str], terms: set[str]) -> int:
    """Query terms matched exactly or by a shared prefix of at least four characters
    (repo/repositories, retire/retired): identifiers abbreviate prose words."""
    count = 0
    prefixes: set[str] | None = None
    for q in query_terms:
        if q in terms:
            count += 1
        elif len(q) >= 4:
            # A term that is a prefix of q, or q a prefix of a term.
            if any(q[:k] in terms for k in range(4, len(q))):
                count += 1
                continue
            if prefixes is None:
                prefixes = {t[:k] for t in terms if len(t) > 4 for k in range(4, len(t))}
            if q in prefixes:
                count += 1
    return count


def _sentences(text: str):
    start = 0
    for match in _SENTENCE_END.finditer(text):
        yield start, match.end()
        start = match.end()
    if start < len(text):
        yield start, len(text)


def _order_expansion(subgraph: Subgraph, seeds: list[ScoredNode], query: str,
                     cache: dict[str, set[str]] | None = None) -> Subgraph:
    """Keep seeds fixed; prioritize nearby evidence and connecting neighbors.

    This orders the already retrieved graph, not the search shortlist. Zero
    lexical overlap never removes a node or edge: semantic-only connections
    remain candidates, and packing reports anything it cannot include.
    """
    if not query.strip() or not seeds:
        return subgraph
    seed_ids = {s.node.id for s in seeds}
    adjacent: dict[str, set[str]] = {}
    for edge in subgraph.edges:
        adjacent.setdefault(edge.source, set()).add(edge.target)
        adjacent.setdefault(edge.target, set()).add(edge.source)
    distance = dict.fromkeys(seed_ids, 0)
    queue = deque(sorted(seed_ids))
    while queue:
        nid = queue.popleft()
        for neighbor in sorted(adjacent.get(nid, set())):
            if neighbor not in distance:
                distance[neighbor] = distance[nid] + 1
                queue.append(neighbor)
    terms = _terms(query)

    def bridges(node: NodeRecord) -> bool:
        # Joins two seeds that share no direct edge. A helper that a seed module
        # contains and a seed function in it calls touches two seeds without
        # connecting anything new.
        linked = sorted(adjacent.get(node.id, set()) & seed_ids)
        return any(b not in adjacent.get(a, set()) for i, a in enumerate(linked) for b in linked[i + 1:])

    def priority(node: NodeRecord):
        # Nearer first, then true bridges, then the node's own match with the
        # query (prefix-tolerant: identifiers abbreviate prose words).
        connects = len(adjacent.get(node.id, set()) & seed_ids)
        return (distance.get(node.id, len(subgraph.nodes)), -int(bridges(node)),
                -_overlap(terms, _evidence_terms(node, cache)), -int(connects >= 2), node.id)

    nodes = sorted(subgraph.nodes, key=priority)
    order = {n.id: i for i, n in enumerate([*(s.node for s in seeds), *(n for n in nodes if n.id not in seed_ids)])}
    edges = sorted(subgraph.edges, key=lambda e: (
        max(order.get(e.source, len(order)), order.get(e.target, len(order))), e.id,
    ))
    return Subgraph(nodes=nodes, edges=edges)


def _reserved_neighbors(subgraph: Subgraph, seeds: list[ScoredNode], query: str, limit: int,
                        cache: dict[str, set[str]] | None = None) -> list[str]:
    """Direct non-seed neighbors whose own text matches the query, best first."""
    if limit <= 0 or not query.strip() or not seeds:
        return []
    seed_ids = {s.node.id for s in seeds}
    links: dict[str, set[str]] = {}
    for edge in subgraph.edges:
        if edge.source in seed_ids and edge.target not in seed_ids:
            links.setdefault(edge.target, set()).add(edge.source)
        elif edge.target in seed_ids and edge.source not in seed_ids:
            links.setdefault(edge.source, set()).add(edge.target)
    terms = _terms(query)
    # A query term the seeds already cover says little about a neighbor; one
    # they miss is what the neighbor can add.
    seed_terms = [_evidence_terms(s.node, cache) for s in seeds]
    weight = {q: 1.0 / (1 + sum(_overlap({q}, st) for st in seed_terms)) for q in terms}
    scored = []
    for node in subgraph.nodes:
        if node.id not in links or node.label == "Module":
            continue  # a file citation adds no location beyond its symbols' sources
        own = _evidence_terms(node, cache)
        gain = sum(w for q, w in weight.items() if _overlap({q}, own))
        if gain < MIN_RESERVE_GAIN:
            continue
        # Prefer a symbol whose own name is mostly about the query.
        name = node.properties.get("name") or node.properties.get("title") or ""
        name_terms = _terms(name) if isinstance(name, str) else set()
        focus = sum(1 for t in name_terms if _overlap({t}, terms)) / len(name_terms) if name_terms else 0.0
        scored.append((-(gain + 0.5 * focus), -len(links[node.id]), node.id))
    return [nid for *_, nid in sorted(scored)[:limit]]


def _text_excerpts(subgraph: Subgraph, query: str) -> list[TextExcerpt]:
    """Offer exact sentence windows; packing decides whether they fit.

    No generation, prefix clipping or fabricated property values. A window
    includes the adjacent sentences when feasible, with a single-sentence
    fallback. Selection is lexical and may miss semantic-only matches.
    """
    terms = _terms(query)
    if not terms:
        return []
    excerpts = []
    for node in subgraph.nodes:
        for prop, value in node.properties.items():
            if prop.startswith("_") or prop in VECTOR_PROPS or not isinstance(value, str) or len(value) < 512:
                continue
            # A long identifier or path is not prose to excerpt.
            if prop in {"id", "path", "name", "title", "signature", "meta", "heading_path"}:
                continue
            # Stream sentence spans: even a very long value needs only the
            # previous/current/next window in memory, not a list of all spans.
            iterator = _sentences(value)
            previous = None
            current = next(iterator, None)
            best = None
            best_score = 0
            while current is not None:
                following = next(iterator, None)
                start, end = current
                score = len(terms & _terms(value[start:end])) if end - start <= 1200 else 0
                if score > best_score:
                    best_score = score
                    best = ((previous[0] if previous else start, following[1] if following else end), current)
                previous, current = current, following
            if best is None:
                continue
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            spans = list(best)
            seen = set()
            for window_start, window_end in spans:
                start, end = window_start, window_end
                while start < end and value[start].isspace():
                    start += 1
                while end > start and value[end - 1].isspace():
                    end -= 1
                if end - start > 1200 or start == end or (start, end) in seen or (start == 0 and end == len(value)):
                    continue
                seen.add((start, end))
                excerpts.append(TextExcerpt(node_id=node.id, property=prop, text=value[start:end],
                                            offset=start, end=end, total_chars=len(value), sha256=digest))
    return excerpts


def retrieval_budget(requested: int | None, default: int) -> int:
    budget = default if requested is None else requested
    if budget < MIN_RETRIEVAL_BUDGET:
        raise ConfigurationError(
            f"Retrieval token_budget must be at least {MIN_RETRIEVAL_BUDGET}.",
            hint="Increase token_budget or GRAG_TOKEN_BUDGET to leave room for metadata.",
        )
    check_size("token_budget", budget, MAX_TOKEN_BUDGET)
    return budget


def mcp_retrieval_text(resp: SearchResponse | ContextResponse) -> str:
    """The actual MCP tool text, also measured before the response is accepted."""
    payload = {
        key: getattr(resp, key)
        for key in (
            "token_estimate",
            "response_token_estimate",
            "truncated",
            "omitted_nodes",
            "omitted_edges",
            "omitted_properties",
            "expansion_limited",
        )
    }
    if resp.token_estimator != "bytes":  # noqa: S105 — counting method
        # Opt-in estimator: say how the estimates above were counted.
        payload["token_estimator"] = resp.token_estimator
    if isinstance(resp, ContextResponse):
        # Requested-ID reads use this to distinguish filtered/missing records
        # from included evidence, including history and paged text. Search
        # already provides canonical seed IDs for follow-up calls.
        payload["included_node_ids"] = resp.included_node_ids
    payload["freshness"] = resp.freshness.model_dump()
    if resp.evidence_policy is not None:
        payload["evidence_policy"] = resp.evidence_policy
        payload["excluded_evidence"] = resp.excluded_evidence
    if isinstance(resp, ContextResponse) and resp.history is not None:
        payload["history"] = resp.history.model_dump()
    if resp.text_excerpts:
        # Exact text is already rendered in context; retain the follow-up
        # coordinates and hash without duplicating that text in the footer.
        payload["text_excerpts"] = [e.model_dump(exclude={"text"}) for e in resp.text_excerpts]
    if isinstance(resp, SearchResponse):
        payload["seeds"] = [
            {"id": s.node.id, "score": round(s.score, 6), "match": s.match}
            for s in resp.seeds
        ]
        if resp.label_hits or resp.label_hits_omitted:
            # Distinct candidates per label, at most eight (requested labels list
            # zeros first). An explicit zero for a memory label means no matching
            # record entered this search; an omitted label is unknown.
            payload["label_hits"] = resp.label_hits
            if resp.label_hits_omitted:
                payload["label_hits_omitted"] = resp.label_hits_omitted
        if resp.unknown_labels:
            # Requested labels with no table in this graph: the scope is wrong
            # (typo or wrong database), not merely unmatched. Do not repeat.
            payload["unknown_labels"] = resp.unknown_labels
        if resp.unknown_labels_omitted:
            # Budget-trimmed unknown labels keep an explicit count, so the
            # wrong-scope signal survives even when no label name fits.
            payload["unknown_labels_omitted"] = resp.unknown_labels_omitted
        if resp.pending_embeddings:
            payload["pending_embeddings"] = resp.pending_embeddings
        if resp.vector_status:
            payload["vector"] = resp.vector_status
        if resp.index_status:
            payload["index"] = resp.index_status
    elif resp.text_page is not None:
        payload["text_page"] = resp.text_page.model_dump()
    if resp.id_aliases:
        # Experimental compact IDs: the context was rendered with them (core.compact_ids);
        # format the footer's ID fields the same way and add the mapping, which the
        # budget measures with the rest of the reply.
        _compact_footer(resp, payload)
    footer = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    context = resp.context
    return f"{context}\n\n---\n{footer}" if context else footer


def _footer_ids(resp: SearchResponse | ContextResponse) -> list[str]:
    ids = [*resp.included_node_ids, *(e.node_id for e in resp.text_excerpts)]
    ids += [x for e in resp.subgraph.edges for x in (e.source, e.target)]
    ids += [s.node.id for s in getattr(resp, "seeds", None) or []]
    if (page := getattr(resp, "text_page", None)) is not None:
        ids.append(page.node_id)
    return ids


def _compact_footer(resp: SearchResponse | ContextResponse, payload: dict) -> None:
    from grag.core.compact_ids import FOOTER_KEY, display, repo_of

    mapping = resp.id_aliases
    if "included_node_ids" in payload:
        payload["included_node_ids"] = [display(i, mapping) for i in payload["included_node_ids"]]
    for excerpt in payload.get("text_excerpts", []):
        excerpt["node_id"] = display(excerpt["node_id"], mapping)
    for seed in payload.get("seeds", []):
        seed["id"] = display(seed["id"], mapping)
    if isinstance(payload.get("text_page"), dict):
        payload["text_page"]["node_id"] = display(payload["text_page"]["node_id"], mapping)
    # Map only aliases this reply actually shows.
    used = {mapping[r]: r for i in _footer_ids(resp) if display(i, mapping) != i and (r := repo_of(i))}
    if used:
        payload[FOOTER_KEY] = dict(sorted(used.items()))


def measure_response(resp: Response, surface: Surface = "rest") -> Response:
    # The estimate counts its own digits; converge before testing the budget.
    resp.token_estimator = current_token_estimator()
    if surface == "mcp":
        from grag.core.compact_ids import current, prepare

        prepare(_footer_ids(resp))  # footer IDs never shown in full key form by mistake
        resp.id_aliases = current()
    resp.response_token_estimate = 0
    while True:
        measured = estimate_tokens(mcp_retrieval_text(resp))
        if surface == "rest":
            measured = max(measured, estimate_tokens(resp.model_dump_json()))
        if measured == resp.response_token_estimate:
            return resp
        resp.response_token_estimate = measured


def _fields(
    packed: PackedContext, expansion_limited: bool, freshness: FreshnessReport | None = None,
) -> dict:
    return {
        "context": packed.text,
        "token_estimate": packed.token_estimate,
        "included_node_ids": packed.included_node_ids,
        "truncated": packed.truncated or expansion_limited,
        "omitted_nodes": packed.omitted_nodes,
        "omitted_edges": packed.omitted_edges,
        "omitted_properties": packed.omitted_properties,
        "expansion_limited": expansion_limited,
        "subgraph": packed.subgraph,
        "freshness": freshness or FreshnessReport(),
        "text_excerpts": packed.text_excerpts,
    }


def pack_search_response(
    subgraph: Subgraph,
    seeds: list[ScoredNode],
    budget: int,
    *,
    pending_embeddings: int = 0,
    vector_status: Literal["off", "error"] | None = None,
    index_status: Literal["refreshing"] | None = None,
    expansion_limited: bool = False,
    freshness: FreshnessReport | None = None,
    query: str = "",
    evidence_policy: EvidenceMode | None = None,
    excluded_evidence: int = 0,
    label_hits: dict[str, int] | None = None,
    label_hits_omitted: int = 0,
    unknown_labels: list[str] | None = None,
    surface: Surface = "rest",
) -> SearchResponse:
    if evidence_policy == "all":
        subgraph = _qualify(subgraph)
    evidence_cache: dict[str, set[str]] = {}
    subgraph = _order_expansion(subgraph, seeds, query, evidence_cache)

    def response(
        packed: PackedContext, hits: dict[str, int], omitted: int,
        unknowns: tuple[str, ...], unknown_omitted: int,
    ) -> SearchResponse:
        nodes = packed.subgraph.node_map()
        return measure_response(
            SearchResponse(
                **_fields(packed, expansion_limited, freshness),
                seeds=[
                    s.model_copy(update={"node": nodes[s.node.id]})
                    for s in seeds
                    if s.node.id in nodes
                ],
                pending_embeddings=pending_embeddings,
                vector_status=vector_status,
                index_status=index_status,
                evidence_policy=evidence_policy,
                excluded_evidence=excluded_evidence,
                label_hits=hits,
                label_hits_omitted=omitted,
                unknown_labels=list(unknowns),
                unknown_labels_omitted=unknown_omitted,
            ),
            surface,
        )

    counts = dict(label_hits or {})
    floor_omitted = label_hits_omitted + len(counts)
    requested_unknown = tuple(unknown_labels or ())

    def attach_metadata(packed: PackedContext) -> SearchResponse:
        # Evidence was packed against the metadata-free floor; now add optional
        # footer metadata only while the complete measured response still fits.
        # Counts yield first: a wrong-scope signal is more actionable than
        # per-label candidate counts. Dropped entries keep an explicit count.
        hits = dict(counts)
        omitted = label_hits_omitted
        unknowns = requested_unknown
        unknown_omitted = 0
        resp = response(packed, hits, omitted, unknowns, unknown_omitted)
        while resp.response_token_estimate > budget and hits:
            hits.popitem()
            omitted += 1
            resp = response(packed, hits, omitted, unknowns, unknown_omitted)
        while resp.response_token_estimate > budget and unknowns:
            unknowns = unknowns[:-1]
            unknown_omitted += 1
            resp = response(packed, hits, omitted, unknowns, unknown_omitted)
        return resp

    # Pack evidence first, measured with every count and unknown label omitted
    # (the smallest footer the metadata can leave behind), so optional footer
    # metadata never decides which evidence survives the packer's limits.
    packed = pack_context(
        subgraph,
        budget,
        [s.node.id for s in seeds],
        measure=lambda p: response(p, {}, floor_omitted, (), len(requested_unknown)).response_token_estimate,
        excerpts=_text_excerpts(subgraph, query),
        reserve=_reserved_neighbors(subgraph, seeds, query, RESERVE_LIMIT, evidence_cache),
    )
    return attach_metadata(packed)


def pack_context_response(
    subgraph: Subgraph,
    budget: int,
    seed_ids: list[str],
    *,
    expansion_limited: bool = False,
    freshness: FreshnessReport | None = None,
    evidence_policy: EvidenceMode | None = None,
    excluded_evidence: int = 0,
    surface: Surface = "rest",
) -> ContextResponse:
    if evidence_policy == "all":
        subgraph = _qualify(subgraph)
    def response(packed: PackedContext) -> ContextResponse:
        return measure_response(ContextResponse(**_fields(packed, expansion_limited, freshness),
                                               evidence_policy=evidence_policy, excluded_evidence=excluded_evidence),
                                surface)

    packed = pack_context(
        subgraph,
        budget,
        seed_ids,
        measure=lambda p: response(p).response_token_estimate,
    )
    return response(packed)


def pack_text_page(
    node: NodeRecord, req: ContextRequest, budget: int, *, freshness: FreshnessReport | None = None,
    page_origin: int = 0, page_total: int | None = None, page_digest: str | None = None,
    surface: Surface = "rest",
) -> ContextResponse:
    if req.evidence == "all" or req.revision is not None:
        node = _qualify(Subgraph(nodes=[node])).nodes[0]
    prop = req.text_property
    if prop is None:
        raise SchemaError("Text paging requires text_property.")
    if prop in VECTOR_PROPS or prop not in node.properties:
        raise SchemaError(
            f"Unknown or non-text property {prop!r} on {node.id}.",
            hint="Use describe_schema to choose a STRING property.",
        )
    value = node.properties[prop]
    if not isinstance(value, str):
        raise SchemaError(f"Property {prop!r} on {node.id} is not a STRING value.")
    digest = page_digest or hashlib.sha256(value.encode("utf-8")).hexdigest()
    total = len(value) if page_total is None else page_total
    if req.text_sha256 is not None and digest != req.text_sha256:
        raise NotFoundError(
            "Text changed since the previous page.",
            hint="Restart with text_offset=0 and omit text_sha256.",
        )
    if req.text_offset > total:
        raise SchemaError(
            "text_offset is beyond the end of the STRING.",
            hint=f"Use a character offset between 0 and {len(value)}.",
        )

    def response(end: int) -> ContextResponse:
        from grag.core.evidence import SAFETY_PROPS

        props = {prop: value[req.text_offset - page_origin : end - page_origin]}
        props.update({k: v for k, v in node.properties.items() if k != prop and k in SAFETY_PROPS})
        if prop != PROVENANCE_SOURCE and node.properties.get(PROVENANCE_SOURCE):
            props[PROVENANCE_SOURCE] = node.properties[PROVENANCE_SOURCE]
        projected = node.model_copy(update={"properties": props})
        packed = pack_context(Subgraph(nodes=[projected]), token_budget=2**63 - 1)
        return measure_response(
            ContextResponse(
                **{
                    **_fields(packed, False, freshness),
                    "truncated": req.text_offset > 0 or end < total,
                },
                text_page=TextPage(
                    node_id=node.id,
                    property=prop,
                    offset=req.text_offset,
                    next_offset=end if end < total else None,
                    total_chars=total,
                    sha256=digest,
                ),
                evidence_policy="all" if req.revision is not None else req.evidence,
            ),
            surface,
        )

    # One estimated token can cover at most four UTF-8 bytes here. Never
    # serialize an entire large property just to discover it cannot fit.
    end_limit = min(page_origin + len(value), req.text_offset + 4 * budget)
    full = response(end_limit)
    if full.response_token_estimate <= budget:
        return full
    low, high = req.text_offset, end_limit - 1
    best: ContextResponse | None = None
    while low <= high:
        middle = (low + high) // 2
        candidate = response(middle)
        if candidate.response_token_estimate <= budget:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if (
        best is None
        or best.text_page is None
        or best.text_page.next_offset == req.text_offset
    ):
        raise ConfigurationError(
            "token_budget cannot fit a text page with its id, citation, and metadata.",
            hint="Increase token_budget; a page must return at least one character.",
        )
    return best
