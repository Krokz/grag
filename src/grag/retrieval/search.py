"""Hybrid retrieval: FTS + vector seeds, RRF fusion, k-hop expansion, and
token-budgeted context packing.

FTS indexes (one per searchable node table, named fts_index_name(table)) are
created lazily on first query and auto-maintained by LadybugDB afterwards.
Vector seeds are best-effort: any failure in the vector path degrades the
search to FTS-only rather than failing the request.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import weakref
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Literal

from grag.config import GragConfig
from grag.core.engine import Engine, extract_subgraph, node_record_from_value
from grag.core.errors import GragError, ResourceLimitError
from grag.core.evidence import current_predicate, exclusion_reason
from grag.core.limits import MAX_EXPANSION_PATHS, bounded_work, candidate_quota
from grag.core.serialize import uses_config_estimator
from grag.core.types import (
    FreshnessReport,
    ScoredNode,
    SearchRequest,
    SearchResponse,
    Subgraph,
    fts_index_name,
    merge_subgraphs,
    split_node_id,
)
from grag.retrieval.lexical import rank_lexical
from grag.retrieval.packing import (
    _with_revisions,
    _with_source_changes,
    pack_search_response,
    retrieval_budget,
)
from grag.retrieval.trace import Recorder
from grag.retrieval.vectors import (
    _ensure_extension,
    _ident,
    candidate_tables,
    pending_embedding_count,
    pk_map_with_fallback,
    string_props,
    vector_candidates,
)

log = logging.getLogger(__name__)

_RRF_K = 60
_MAX_EXPANSION_PATHS = 512  # per seed; bounds path enumeration on dense graphs


LABEL_HITS_LIMIT = 8  # label_hits entries per response; the rest are counted as omitted
EXACT_MATCH_WINDOW = 64  # fused candidates inspected for exact identifier names
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CAMEL_CASE = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+$")


def identifier_tokens(query: str) -> set[str]:
    """Query words that read as code identifiers: an underscore, or CamelCase with
    at least two humps. Capitalized ordinary words never qualify."""
    return {t for t in _IDENTIFIER.findall(query) if "_" in t or _CAMEL_CASE.match(t)}


def _promote_exact_identifiers(fused: list[ScoredNode], query: str) -> list[ScoredNode]:
    """Within the first EXACT_MATCH_WINDOW fused candidates, move nodes whose ``name``
    equals an identifier token of the query to the front, keeping their fused order
    among themselves and leaving every other candidate in place. Promotion happens
    before diversity and packing and does not guarantee delivery; candidates beyond
    the window are never promoted."""
    tokens = identifier_tokens(query)
    if not tokens:
        return fused
    head, tail = fused[:EXACT_MATCH_WINDOW], fused[EXACT_MATCH_WINDOW:]

    def is_exact(scored: ScoredNode) -> bool:
        name = scored.node.properties.get("name")
        return isinstance(name, str) and name in tokens  # non-string names are left in place

    exact = [s for s in head if is_exact(s)]
    if not exact:
        return fused
    rest = [s for s in head if not is_exact(s)]
    return [*exact, *rest, *tail]


@uses_config_estimator
@bounded_work
def search_knowledge(
    engine: Engine,
    config: GragConfig,
    req: SearchRequest,
    *,
    index_status: Literal["refreshing"] | None = None,
    freshness: FreshnessReport | None = None,
    surface: Literal["rest", "mcp"] = "rest",
) -> SearchResponse:
    top_k = max(1, req.top_k)
    now = dt.datetime.now(dt.timezone.utc)
    trace = Recorder(req.query, top_k=top_k, hops=req.hops, token_budget=req.token_budget,
                     labels=req.labels, evidence=req.evidence, surface=surface)
    excluded: set[str] = set()

    def eligible(scored: ScoredNode) -> bool:
        if req.evidence == "current" and exclusion_reason(scored.node, now):
            excluded.add(scored.node.id)
            return False
        return True
    hops = max(0, min(req.hops, config.max_hops))
    budget = retrieval_budget(req.token_budget, config.default_token_budget)
    pk = pk_map_with_fallback(engine)
    tables = candidate_tables(engine, config, req.labels)
    # A requested label with no table is reported explicitly: it means the scope
    # is wrong (typo or wrong database), not that the label matched nothing.
    unknown_labels = sorted(set(req.labels or ()) - set(tables))
    # Oversample each label so fusion/diversity can select beyond a modality's
    # first top_k. A bounded shortlist is not an exhaustive graph-wide ranking.
    candidate_k = candidate_quota(tables, max(32, 4 * top_k))

    fts_list: list[ScoredNode] = []
    vec_list: list[ScoredNode] = []
    pending = 0
    vector_status: Literal["off", "error"] | None = None
    if req.query.strip():
        text_properties = {table: string_props(engine, table) for table in tables}
        for table in tables:
            fts_list.extend(
                _fts_seeds(
                    engine,
                    table,
                    req.query,
                    candidate_k,
                    pk,
                    cols=text_properties[table],
                    evidence_now=now if req.evidence == "current" else None,
                )
            )
        fts_list = rank_lexical(engine, [s for s in fts_list if eligible(s)], req.query, text_properties)
        trace.lap("lexical")
        if config.embedder is None:
            vector_status = "off"
        else:
            try:
                vec_list = vector_candidates(
                    engine, config, req.query, tables, candidate_k, per_table=True,
                    evidence_now=now if req.evidence == "current" else None,
                )
                vec_list = [s for s in vec_list if eligible(s)]
                pending = sum(
                    pending_embedding_count(engine, config, t) for t in tables
                )
            except ResourceLimitError:
                raise  # never conceal exhausted work as ordinary FTS-only retrieval
            except Exception as exc:  # noqa: BLE001 — vector path is best-effort
                log.warning("Vector search skipped, degrading to FTS-only: %s", exc)
                vector_status = "error"

    # Distinct candidate nodes per label across modalities. At most eight labels
    # are reported so the footer cannot crowd out deliverable evidence: requested
    # labels list their zeros first, an unrestricted search lists labels with hits,
    # and label_hits_omitted counts the rest. An omitted label is unknown, not
    # zero; a requested label with no table appears in unknown_labels instead.
    seen: dict[str, set[str]] = {table: set() for table in tables}
    for scored in (*fts_list, *vec_list):
        seen.setdefault(scored.node.label, set()).add(scored.node.id)
    counts = (
        {table: len(seen.get(table, ())) for table in tables}
        if req.labels
        else {table: len(ids) for table, ids in seen.items() if ids}
    )
    ordered = sorted(counts.items(), key=lambda item: (item[1] != 0, -item[1], item[0]))
    label_hits = dict(ordered[:LABEL_HITS_LIMIT])
    label_hits_omitted = len(ordered) - len(label_hits)
    trace.lap("vector")
    fused = _promote_exact_identifiers(_rrf_fuse({"fts": fts_list, "vector": vec_list}), req.query)
    selection: dict[str, str] = {}
    if req.intent == "implementation" and not req.labels and req.query.strip():
        fused, selection = _pair_implementation(
            engine, req.query, fused, tables, text_properties, pk, top_k,
            eligible=eligible, evidence_now=now if req.evidence == "current" else None, trace=trace)
    seeds = _diversify(fused, top_k, config.search_label_cap)
    trace.lap("fusion")
    if req.evidence == "current" and req.query.strip():
        # The SQL lifecycle predicate removes hidden rows before the
        # Python-side exclusion count ever sees them, so any reply — even one
        # with plausible seeds — can conceal the record that mattered. Re-probe
        # the bounded candidate pool without the predicate and classify each
        # hit directly, so eligible records are never misreported as hidden.
        # FTS only: the vector path embeds pending nodes as a side effect,
        # which would mutate the graph from a diagnostic, drift the pool
        # between probes and stale the pending-embedding count. ResourceLimitError
        # propagates like any primary-path probe; exhausted work is never
        # concealed as an ordinary result.
        for table in tables:
            for scored in _fts_seeds(
                engine, table, req.query, candidate_k, pk,
                cols=text_properties[table], evidence_now=None,
            ):
                if exclusion_reason(scored.node, now):
                    excluded.add(scored.node.id)
    expanded, expansion_limited = _expand_neighborhood(
        engine, _seed_refs(seeds, pk), hops, pk,
        excluded=excluded if req.evidence == "current" else None, now=now,
    )
    subgraph = merge_subgraphs(Subgraph(nodes=[s.node for s in seeds]), expanded)
    trace.lap("expansion")
    # Ordinary reads carry the guard token, so correction needs no Cypher detour.
    response = pack_search_response(
        _with_source_changes(_with_revisions(subgraph)),
        seeds,
        budget,
        pending_embeddings=pending,
        vector_status=vector_status,
        index_status=index_status,
        expansion_limited=expansion_limited,
        freshness=freshness,
        query=req.query,
        evidence_policy=req.evidence,
        excluded_evidence=len(excluded),
        label_hits=label_hits,
        label_hits_omitted=label_hits_omitted,
        unknown_labels=unknown_labels,
        surface=surface,
        selection={k: v for k, v in selection.items() if k in {s.node.id for s in seeds}},
    )
    if req.similarity:
        cosine: dict[str, float] = {}
        for scored in vec_list:
            cosine[scored.node.id] = max(scored.score, cosine.get(scored.node.id, -1.0))
        response.similarity = {s.node.id: round(cosine[s.node.id], 4) for s in response.seeds if s.node.id in cosine}
        response.similarity_model = config.embedder.model if config.embedder and vector_status is None else None
    if trace.enabled:
        trace.lap("packing")
        trace.scored("fts", fts_list)
        trace.scored("vector", vec_list)
        trace.scored("fused", fused)
        trace.scored("seeds", seeds)
        trace.set("label_cap", config.search_label_cap)
        trace.ids("excluded", excluded)
        trace.set("expansion", {"nodes": len(expanded.nodes), "edges": [[e.source, e.type, e.target] for e in expanded.edges][:256],
                                "edges_total": len(expanded.edges), "limited": expansion_limited})
        seed_ids = [s.node.id for s in seeds]
        trace.ids("prepack", [n.id for n in subgraph.nodes], first=seed_ids)
        trace.ids("packed", [n.id for n in response.subgraph.nodes], first=[i for i in seed_ids if i in
                                                                             {n.id for n in response.subgraph.nodes}])
        trace.set("truncated", response.truncated)
        trace.set("response_token_estimate", response.response_token_estimate)
    trace.finish()
    return response


# ---------------------------------------------------------------------------
# Experimental implementation intent (opt-in)
# ---------------------------------------------------------------------------

_DOC_SEED_LABELS = frozenset({"Section", "Chunk", "Document"})


def _pair_implementation(
    engine: Engine, query: str, mixed: list[ScoredNode], tables: list[str], text_properties: dict[str, list[str]],
    pk: dict[str, str], top_k: int, *, eligible: Callable[[ScoredNode], bool], evidence_now: dt.datetime | None,
    trace: Recorder,
) -> tuple[list[ScoredNode], dict[str, str]]:
    """Rank a Function-only list independently of the mixed list and combine them only here.

    Keeps the strongest mixed lead first. Then adds one Function: the best-ranked one in the
    Function list that a document section among the mixed top_k mentions (a MENTIONS_FUNCTION
    edge written at docs ingest), placed with that section; else the Function list's first.
    The rest keeps mixed order, deduplicated. One extra FTS query and ranking pass; the
    caller's top_k and token budget are unchanged. Uses no evaluation data."""
    if "Function" not in tables or not mixed:
        return mixed, {}
    reasons = {mixed[0].node.id: "mixed_lead"}
    if mixed[0].node.label == "Function":
        trace.set("pairing", {"skipped": "mixed lead is a Function"})
        return mixed, reasons
    function_k = candidate_quota(["Function"], max(32, 4 * top_k))
    functions = _fts_seeds(engine, "Function", query, function_k, pk, cols=text_properties["Function"],
                           evidence_now=evidence_now)
    functions = rank_lexical(engine, [s for s in functions if eligible(s)], query,
                             {"Function": text_properties["Function"]})
    if not functions:
        trace.set("pairing", {"skipped": "no Function candidate"})
        return mixed, reasons
    docs = [s for s in mixed[:top_k] if s.node.label in _DOC_SEED_LABELS]
    mentioned: dict[str, str] = {}  # Function node ID -> mentioning doc seed ID (best mixed rank)
    if docs and "Section" in tables:
        section_of: dict[str, str] = {}
        for seed in docs:
            label, key = split_node_id(seed.node.id)
            if label == "Section":
                section_of.setdefault(key, seed.node.id)
            elif label == "Chunk":
                with suppress(Exception):
                    for (sid,) in engine.execute("MATCH (c:Chunk)-[:IN_SECTION]->(s:Section) WHERE c.id = $k "
                                                 "RETURN s.id", {"k": key}).rows:
                        section_of.setdefault(str(sid), seed.node.id)
        with suppress(Exception):
            rows = engine.execute("MATCH (s:Section)-[:MENTIONS_FUNCTION]->(f:Function) WHERE s.id IN $ids "
                                  "RETURN s.id, f.id", {"ids": list(section_of)}).rows
            ranks = {seed.node.id: i for i, seed in enumerate(docs)}
            for sid, fid in rows:
                doc = section_of[str(sid)]
                fn = f"Function:{fid}"
                if fn not in mentioned or ranks[doc] < ranks[mentioned[fn]]:
                    mentioned[fn] = doc
    by_id = {s.node.id: s for s in mixed}
    pick = next((f for f in functions[:top_k] if f.node.id in mentioned), None)
    order = [mixed[0]]
    if pick is not None:
        doc = mentioned[pick.node.id]
        reasons[pick.node.id] = f"implementation: mentioned by {doc}"
        order.append(by_id.get(pick.node.id, pick))
        if doc != mixed[0].node.id:
            reasons[doc] = f"documentation: mentions {pick.node.id}"
            order.append(by_id[doc])
    else:
        pick = functions[0]
        reasons[pick.node.id] = "implementation: best Function-only candidate"
        order.append(by_id.get(pick.node.id, pick))
    chosen = {s.node.id for s in order}
    order += [s for s in mixed if s.node.id not in chosen]
    trace.set("pairing", {"functions": [f.node.id for f in functions[:top_k]], "reasons": reasons,
                          "mixed_rank_of_pick": next((i for i, s in enumerate(mixed) if s.node.id == pick.node.id), None)})
    return order, reasons


# ---------------------------------------------------------------------------
# FTS seeds
# ---------------------------------------------------------------------------


_FTS_INDEXES: weakref.WeakKeyDictionary[Engine, set[str]] = weakref.WeakKeyDictionary()


def _fts_seeds(
    engine: Engine,
    table: str,
    query: str,
    top_k: int,
    pk: dict[str, str],
    *,
    cols: list[str] | None = None,
    evidence_now: dt.datetime | None = None,
) -> list[ScoredNode]:
    if cols is None:
        cols = string_props(engine, table)
    if not cols:
        return []  # nothing indexable on this table
    _ensure_extension(engine, "FTS")
    index = fts_index_name(table)
    _ensure_fts_index(engine, table, index, cols)
    cypher = (
        f"CALL QUERY_FTS_INDEX('{_ident(table)}', '{index}', $q, TOP := {int(top_k)}) "
        "RETURN node, score"
    )
    params = {"q": query}
    predicate = current_predicate(engine, table, "node") if evidence_now is not None else "true"
    if predicate != "true" and evidence_now is not None:
        # Native TOP runs before WHERE. Filter first so a table's retired
        # memories cannot monopolize the bounded shortlist.
        cypher = (f"CALL QUERY_FTS_INDEX('{_ident(table)}', '{index}', $q) "
                  f"WITH node, score WHERE {predicate} RETURN node, score "
                  f"ORDER BY score DESC, node.{_ident(pk[table])} LIMIT {int(top_k)}")
        params["evidence_now"] = evidence_now.isoformat()
    try:
        res = engine.execute(cypher, params)
    except ResourceLimitError:
        raise
    except GragError:
        # reader may hold a stale catalog; the write connection is authoritative
        res = engine.execute_write(cypher, params)
    # TOP bounds the set, but the native API does not promise result-row order.
    return sorted(
        [
            ScoredNode(
                node=node_record_from_value(nv, pk), score=float(score), match="fts"
            )
            for nv, score in res.rows
        ],
        key=lambda s: (-s.score, s.node.id),
    )


def _ensure_fts_index(engine: Engine, table: str, index: str, cols: list[str]) -> None:
    """Create the FTS index once per engine. Create-first (duplicate error
    tolerated) because a failed QUERY_FTS_INDEX probe poisons the
    connection's catalog for that index name."""
    ensured = _FTS_INDEXES.setdefault(engine, set())
    if index in ensured:
        return
    col_list = "[" + ", ".join(f"'{c}'" for c in cols) + "]"
    try:
        engine.execute_write(
            f"CALL CREATE_FTS_INDEX('{_ident(table)}', '{index}', {col_list})"
        )
    except GragError as exc:
        if "already exists" not in str(exc):
            raise
    ensured.add(index)


def refresh_fts_index(engine: Engine, table: str) -> None:
    """Rebuild an existing FTS index whose columns no longer match the table's
    STRING properties, e.g. after ALTER ADD. The DROP/CREATE procedures need
    auto-transaction mode, so call this after the schema change commits. A
    crash between them leaves no index, which the next search recreates."""
    index = fts_index_name(table)
    with engine.serialized_writes():
        rows = engine.execute_write("CALL SHOW_INDEXES() RETURN *").rows
        current = next((list(row[3]) for row in rows if row[0] == table and row[1] == index), None)
        cols = string_props(engine, table)
        if current is None or sorted(current) == sorted(cols):
            return
        _ensure_extension(engine, "FTS")
        _FTS_INDEXES.setdefault(engine, set()).discard(index)
        engine.execute_write(f"CALL DROP_FTS_INDEX('{_ident(table)}', '{index}')")
        if cols:
            _ensure_fts_index(engine, table, index, cols)


# ---------------------------------------------------------------------------
# reciprocal rank fusion
# ---------------------------------------------------------------------------


def _rrf_fuse(lists: dict[str, list[ScoredNode]]) -> list[ScoredNode]:
    """Fuse score-ordered modalities with competition ranks for equal scores.

    Duplicate hits contribute once per modality. Node IDs break final ties,
    never dict, table, query-label or native result-row order. The match label
    comes from the better modality rank; 'fts' wins ties.
    """
    ranks: dict[str, dict[str, int]] = {}
    nodes: dict[str, Any] = {}
    for source, lst in sorted(lists.items()):
        unique: dict[str, ScoredNode] = {}
        for scored in lst:
            if not math.isfinite(scored.score):
                continue
            old = unique.get(scored.node.id)
            if old is None or scored.score > old.score:
                unique[scored.node.id] = scored
        previous: float | None = None
        rank = 0
        for i, scored in enumerate(
            sorted(unique.values(), key=lambda s: (-s.score, s.node.id))
        ):
            if scored.score != previous:
                rank = i + 1
            previous = scored.score
            nid = scored.node.id
            nodes.setdefault(nid, scored.node)
            ranks.setdefault(nid, {})[source] = rank
    fused = []
    for nid, src_ranks in ranks.items():
        score = sum(1.0 / (_RRF_K + r) for r in src_ranks.values())
        fts_r = src_ranks.get("fts")
        vec_r = src_ranks.get("vector")
        match: Literal["fts", "vector"] = (
            "fts"
            if (fts_r is not None and (vec_r is None or fts_r <= vec_r))
            else "vector"
        )
        fused.append(ScoredNode(node=nodes[nid], score=score, match=match))
    fused.sort(key=lambda s: (-s.score, s.node.id))
    return fused


def _diversify(fused: list[ScoredNode], top_k: int, cap: int) -> list[ScoredNode]:
    """Cap how many fused top_k seeds one label may occupy. A label over the cap
    defers its extra seeds to a hold pool; after the main pass each label takes
    its best remaining held seeds (rank order) until top_k is filled. This keeps
    a large table (e.g. code Functions) from crowding out every other label
    while never dropping it entirely. cap <= 0 disables (pure RRF order)."""
    if cap <= 0:
        return fused[:top_k]
    held: list[ScoredNode] = []
    chosen: list[ScoredNode] = []
    counts: dict[str, int] = {}
    for s in fused:
        label = s.node.label
        if len(chosen) >= top_k:
            break
        if counts.get(label, 0) < cap:
            chosen.append(s)
            counts[label] = counts.get(label, 0) + 1
        else:
            held.append(s)
    # Backfill from held seeds (still fused-rank order) if we under-filled.
    for s in held:
        if len(chosen) >= top_k:
            break
        chosen.append(s)
    return chosen


# ---------------------------------------------------------------------------
# k-hop expansion
# ---------------------------------------------------------------------------


def _seed_refs(seeds: list[ScoredNode], pk: dict[str, str]) -> list[tuple[str, Any]]:
    """(label, pk value) for each seed, deduped in fused order. Seeds whose
    table has no known pk are skipped (they still appear in the subgraph)."""
    refs: list[tuple[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for s in seeds:
        label = s.node.label
        p = pk.get(label)
        if not p:
            continue
        key = s.node.properties.get(p)
        if key is None:
            continue
        dedupe = (label, str(key))
        if dedupe in seen:
            continue
        seen.add(dedupe)
        refs.append((label, key))
    return refs


def _expand_neighborhood(
    engine: Engine, seed_refs: list[tuple[str, Any]], hops: int, pk: dict[str, str],
    *, excluded: set[str] | None = None, now: dt.datetime | None = None,
) -> tuple[Subgraph, bool]:
    """Undirected k-hop neighborhood of the seed nodes, across all rel types."""
    if hops <= 0 or not seed_refs:
        return Subgraph(), False
    subs = []
    limited = False
    remaining = MAX_EXPANSION_PATHS
    for label, key in seed_refs:
        if remaining == 0:
            limited = True
            break
        cap = min(_MAX_EXPANSION_PATHS, remaining)
        p = pk.get(label)
        if not p:
            continue
        res = engine.execute(
            f"MATCH p = (a:{_ident(label)} {{{_ident(p)}: $key}})-[*1..{int(hops)}]-(b) "
            f"RETURN p LIMIT {cap + 1}",
            {"key": key},
        )
        if len(res.rows) > cap:
            limited = True
            res.rows = res.rows[:cap]
        remaining -= len(res.rows)
        if excluded is None:
            subs.append(extract_subgraph(res, pk))
        else:
            # Reject the complete path: inactive evidence must not become a
            # hidden bridge to apparently connected current facts.
            for row in res.rows:
                path = extract_subgraph(type(res)(columns=res.columns, rows=[row]), pk)
                hidden = {n.id for n in path.nodes if exclusion_reason(n, now or dt.datetime.now(dt.timezone.utc))}
                excluded.update(hidden)
                if not hidden:
                    subs.append(path)
    return (merge_subgraphs(*subs) if subs else Subgraph()), limited
