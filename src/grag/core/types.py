"""Frozen data contracts for grag.

Every layer (core, retrieval, api, mcp_server, ingest, ui) codes against the
models and constants in this module. Treat as immutable.

Tool / endpoint contract (MCP tool = REST endpoint, same payloads):

    describe_schema()                 GET  /api/schema         -> SchemaDocument
    define_schema(req)                POST /api/schema/define  -> SchemaDocument
    upsert_nodes(req)                 POST /api/nodes/upsert   -> MutationSummary
    upsert_edges(req)                 POST /api/edges/upsert   -> MutationSummary
    cypher_query(req)                 POST /api/query          -> QueryResponse
    search_knowledge(req)             POST /api/search         -> SearchResponse
    get_context(req)                  POST /api/context        -> ContextResponse
    ingest_code(req)                  POST /api/ingest/code    -> CodeIngestResponse
    (ingest)                          POST /api/ingest         -> IngestResponse
    ingest_code(req, background=true) POST /api/jobs/ingest/code -> JobRecord (202)
    (ingest, background)              POST /api/jobs/ingest    -> JobRecord (202)
    job_status(job_id)                GET  /api/jobs/{id}      -> JobRecord
    (jobs)                            GET  /api/jobs           -> {"jobs": [JobRecord]}
    (backup)                          GET  /api/export         -> JSONL stream (grag export)
    (ui)                              GET  /api/graph/sample   -> GraphSample
    (ui)                              GET  /api/graph/full     -> GraphSample
    (freshness)                       GET  /api/index/status   -> per-root generations/errors
    (ui)                              GET  /api/health         -> {"status": "ok", "version": str}

Internal module contract (implemented by later waves, called via grag.service):

    grag.core.schema.build_schema_document(engine, config) -> SchemaDocument
    grag.core.schema.pk_map(engine) -> dict[str, str]          # label -> pk prop
    grag.core.schema.table_stats(engine) -> GraphStats
    grag.core.mutate.define_schema(engine, config, DefineSchemaRequest) -> SchemaDocument
    grag.core.mutate.upsert_nodes(engine, config, UpsertNodesRequest) -> MutationSummary
    grag.core.mutate.upsert_edges(engine, config, UpsertEdgesRequest) -> MutationSummary
    grag.core.serialize.pack_context(subgraph, token_budget, seed_ids=None) -> PackedContext
    grag.retrieval.search.search_knowledge(engine, config, SearchRequest) -> SearchResponse
    grag.retrieval.context.get_context(engine, config, ContextRequest) -> ContextResponse
    grag.retrieval.vectors.vector_candidates(engine, config, query, labels, top_k) -> list[ScoredNode]
    grag.ingest.loaders.ingest_documents(engine, config, IngestRequest) -> IngestResponse
    grag.ingest.code.ingest_code(engine, config, CodeIngestRequest) -> CodeIngestResponse
    grag.api.main.create_app(config) -> fastapi.FastAPI
    grag.mcp_server.server.run(config) -> None

Storage conventions:

    * Properties starting with "_" are grag-internal (provenance, vector
      codes). Tool callers never write them directly; the mutation layer
      rejects them.
    * define_schema records every table in META_TABLE so introspection and
      canonical node ids work without parsing DDL. Tables created via raw
      cypher are still introspected (SHOW_TABLES / TABLE_INFO fallback).
    * Vector columns (EMBEDDING_PROP etc.) are added lazily via ALTER TABLE by
      the retrieval layer the first time embeddings are enabled for a table —
      never by the mutation layer.
    * FTS: one index per searchable node table, named fts_index_name(table),
      over its STRING props (excluding reserved/vector columns), created and
      maintained by the retrieval layer.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePath
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

# --- reserved property conventions ---------------------------------------------

RESERVED_PREFIX = "_"
PROVENANCE_SOURCE = "_source"  # STRING: origin of a fact (file, url, doc id)
PROVENANCE_CREATED_AT = "_created_at"  # TIMESTAMP: write time
DOCUMENT_OWNER_PROP = "_document_owner"  # STRING: loader-owned edge's document id

EMBEDDING_PROP = "embedding"  # FLOAT[dim]: exact vector, rescore source of truth
EMB_MAGNITUDE_PROP = "_emb_r"  # DOUBLE: ||v|| at write time (polar split)
EMB_CODE_PROP = "_emb_code"  # UINT8[]: quantized direction codes
EMB_MODEL_PROP = "_emb_model"  # STRING: embedder model id
EMB_FINGERPRINT_PROP = "_emb_fingerprint"  # STRING: embedding configuration identity

VECTOR_PROPS = {
    EMBEDDING_PROP, EMB_MAGNITUDE_PROP, EMB_CODE_PROP, EMB_MODEL_PROP, EMB_FINGERPRINT_PROP,
}

# Registry of grag-managed tables:
# (name STRING, kind STRING['node'|'rel'], pk STRING, searchable BOOL,
#  from_label STRING, to_label STRING)
META_TABLE = "_grag_tables"

VectorCodec = Literal["fp32", "int8", "binary", "polar"]
CypherType = Literal["STRING", "INT64", "DOUBLE", "BOOL", "DATE", "TIMESTAMP"]


def fts_index_name(table: str) -> str:
    return f"grag_fts__{table}"


def make_node_id(label: str, key: Any) -> str:
    """Canonical external node id used across tools, API and UI."""
    return f"{label}:{key}"


def split_node_id(node_id: str) -> tuple[str, str]:
    """Inverse of make_node_id: 'Label:key' -> ('Label', 'key')."""
    label, _, key = node_id.partition(":")
    return label, key


# --- graph primitives -----------------------------------------------------------


class NodeRecord(BaseModel):
    id: str  # make_node_id(label, primary_key_value)
    label: str
    properties: dict[str, Any] = Field(default_factory=dict)


class EdgeRecord(BaseModel):
    id: str  # f"{type}:{source}->{target}"
    type: str
    source: str  # NodeRecord.id of the source node
    target: str  # NodeRecord.id of the target node
    properties: dict[str, Any] = Field(default_factory=dict)


class Subgraph(BaseModel):
    nodes: list[NodeRecord] = Field(default_factory=list)
    edges: list[EdgeRecord] = Field(default_factory=list)

    def node_map(self) -> dict[str, NodeRecord]:
        return {n.id: n for n in self.nodes}


def merge_subgraphs(*subs: Subgraph) -> Subgraph:
    nodes: dict[str, NodeRecord] = {}
    edges: dict[str, EdgeRecord] = {}
    for sub in subs:
        for n in sub.nodes:
            nodes.setdefault(n.id, n)
        for e in sub.edges:
            edges.setdefault(e.id, e)
    return Subgraph(nodes=list(nodes.values()), edges=list(edges.values()))


# --- schema ---------------------------------------------------------------------


class PropertySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    type: CypherType = "STRING"


class NodeTableSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    primary_key: str = "id"
    properties: list[PropertySpec] = Field(default_factory=list)
    searchable: bool = True  # retrieval layer maintains an FTS index on STRING props


class RelTableSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    from_label: str
    to_label: str
    properties: list[PropertySpec] = Field(default_factory=list)


class DefineSchemaRequest(BaseModel):
    node_tables: list[NodeTableSpec] = Field(default_factory=list)
    rel_tables: list[RelTableSpec] = Field(default_factory=list)
    if_not_exists: bool = True
    # A new table whose name is a near-duplicate of an existing one (case,
    # plural, punctuation: "Decisions" vs "Decision") is refused with a hint
    # to reuse it — the main way agent-built graphs fragment. Set True to
    # create it anyway.
    allow_similar: bool = False
    # Adopt a versioned built-in schema instead of listing tables (see
    # grag.core.presets). Additive and idempotent; conflicts are reported.
    preset: Literal["memory"] | None = None

    @model_validator(mode="after")
    def _preset_alone(self) -> DefineSchemaRequest:
        if self.preset is not None and (self.node_tables or self.rel_tables):
            raise ValueError("preset cannot be combined with node_tables or rel_tables; adopt it in a separate call")
        return self


class PropertyDoc(BaseModel):
    name: str
    type: str
    is_primary_key: bool = False


class NodeTableDoc(BaseModel):
    name: str
    properties: list[PropertyDoc] = Field(default_factory=list)
    row_count: int | None = None  # unknown when detail=compact
    sample_keys: list[str] = Field(default_factory=list)
    searchable: bool = False


class RelTableDoc(BaseModel):
    name: str
    from_label: str = ""
    to_label: str = ""
    properties: list[PropertyDoc] = Field(default_factory=list)
    row_count: int | None = None


FreshnessMode = Literal["allow_stale", "wait", "require"]
FreshnessState = Literal["fresh", "checking", "refreshing", "stale", "error", "unknown", "disabled"]


class ReadPolicy(BaseModel):
    freshness: FreshnessMode = "allow_stale"
    freshness_timeout_ms: int = Field(default=5000, ge=0, le=60_000)


class FreshnessReport(BaseModel):
    """Code-index verification, as of checked_at; not a filesystem snapshot."""

    status: FreshnessState = "disabled"
    checked_at: str | None = None
    timed_out: bool = False


SchemaDetail = Literal["compact", "full"]


class PresetReport(BaseModel):
    """What one preset adoption did. Conflicts were reported, not changed."""

    name: str
    version: int
    previous_version: int | None = None
    created: list[str] = Field(default_factory=list)  # table names
    added: list[str] = Field(default_factory=list)  # "Label.property"
    conflicts: list[str] = Field(default_factory=list)


class SchemaDocument(BaseModel):
    """Full schema introspection. `text` is the prompt-shaped rendering an LLM
    anchors on before writing Cypher — keep it compact."""

    node_tables: list[NodeTableDoc] = Field(default_factory=list)
    rel_tables: list[RelTableDoc] = Field(default_factory=list)
    text: str = ""
    detail: SchemaDetail = "full"
    schema_revision: str = ""
    unchanged: bool = False
    freshness: FreshnessReport = Field(default_factory=FreshnessReport)
    preset: PresetReport | None = None  # only on define_schema with a preset


# --- mutation -------------------------------------------------------------------


class EvidenceUpdate(BaseModel):
    """Opt a memory into history, or patch its explicit evidence lifecycle."""

    model_config = ConfigDict(extra="forbid")
    state: Literal["current", "superseded", "retracted"] | None = None
    review: Literal["unreviewed", "accepted", "disputed"] | None = None
    expires_at: datetime | None = None
    superseded_by: str | None = Field(default=None, min_length=3, max_length=2048)
    actor: str | None = Field(default=None, max_length=256)
    reason: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def explicit_values(self) -> EvidenceUpdate:
        for field in ("state", "review"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.expires_at is not None and self.expires_at.utcoffset() is None:
            raise ValueError("expires_at requires an explicit timezone")
        return self


class UpsertNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    key: Any  # primary key value
    properties: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None  # provenance -> _source
    expected_revision: str | None = Field(default=None, pattern=r"^(absent|[0-9a-f]{64})$")
    evidence: EvidenceUpdate | None = None
    # Provenance to record only if this write creates the node (grag remember's
    # "grag remember" default). Deciding create-vs-update on the server keeps
    # the request, and so its retry identity, the same on every attempt; an
    # update keeps the stored _source. Internal: hidden from tool schemas.
    create_source: SkipJsonSchema[str | None] = None
    # Lost-update guard that a client read immediately before a deliberate
    # replacement (``remember --overwrite --track-history``). It is enforced
    # exactly like expected_revision on the attempt that writes, but it is not
    # caller intent: retry identity records only that a guard was observed, so
    # an exact retry still replays its receipt after the first attempt advanced
    # the revision. Explicit expected_revision stays part of retry identity.
    # Internal: hidden from tool schemas to keep MCP discovery unchanged.
    observed_revision: SkipJsonSchema[str | None] = Field(
        default=None, pattern=r"^(absent|[0-9a-f]{64})$"
    )

    @model_validator(mode="after")
    def _one_guard(self) -> UpsertNode:
        if self.observed_revision is not None and self.expected_revision is not None:
            raise ValueError("Use either expected_revision or observed_revision, not both")
        return self


class UpsertEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    from_label: str
    from_key: Any
    to_label: str
    to_key: Any
    properties: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None
    # Legacy tokens must still validate so exact persisted receipts can replay.
    # A new guarded edit with a legacy token fails explicitly before any writes.
    expected_revision: str | None = Field(default=None, pattern=r"^(absent|(?:r2:)?[0-9a-f]{64})$")


class UpsertNodesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nodes: list[UpsertNode]
    edges: list[UpsertEdge] = Field(default_factory=list)
    operation_id: str | None = Field(default=None, min_length=1, max_length=128, strict=True)
    # The writer's checkout, so checkout-relative citations in a source anchor without a
    # code index. Resolution context only: never stored, and not part of a retry's identity.
    anchor_roots: list[str] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _absolute_roots(self) -> UpsertNodesRequest:
        if any(len(root) > 4096 or not PurePath(root).is_absolute() for root in self.anchor_roots):
            raise ValueError("anchor_roots must be absolute paths")
        return self


class UpsertEdgesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edges: list[UpsertEdge]
    operation_id: str | None = Field(default=None, min_length=1, max_length=128, strict=True)


class MutationSummary(BaseModel):
    nodes: int = 0
    edges: int = 0
    warnings: list[str] = Field(default_factory=list)
    operation_id: str | None = None
    replayed: bool = False
    revisions: dict[str, str] = Field(default_factory=dict)
    # Per-node history disposition: "created" (no prior version existed),
    # "recorded" (a prior version is retained in history), or "not_recorded"
    # (a prior version was overwritten without retention — a successful guard
    # does not imply history; include evidence to retain it).
    history: dict[str, str] = Field(default_factory=dict)


# --- query ----------------------------------------------------------------------


class QueryRequest(ReadPolicy):
    cypher: str = Field(max_length=65_536)
    limit: int | None = None  # clamped to [1, config.max_query_limit]


class QueryResponse(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    subgraph: Subgraph = Field(default_factory=Subgraph)
    freshness: FreshnessReport = Field(default_factory=FreshnessReport)


# --- retrieval ------------------------------------------------------------------

# A successful response needs room for its graph and completeness metadata.
MIN_RETRIEVAL_BUDGET = 256
EvidenceMode = Literal["current", "all"]


class SearchRequest(ReadPolicy):
    query: str = Field(max_length=8192)
    top_k: int = Field(default=8, ge=1, le=64)
    hops: int = 1  # clamped to config.max_hops
    labels: list[str] | None = Field(default=None, max_length=64)  # seed tables
    token_budget: int | None = Field(default=None, ge=MIN_RETRIEVAL_BUDGET, le=32_768)
    evidence: EvidenceMode = "current"
    # Report each returned seed's raw query cosine similarity (vector modality
    # only) in SearchResponse.similarity. Fused RRF scores are rank-based and
    # cannot be thresholded; push delivery needs an absolute confidence signal.
    similarity: bool = False
    # Experimental, opt-in: the caller states it wants the implementation. Ranks a
    # separate Function-only list next to the ordinary mixed list and, at selection
    # only, keeps the mixed lead and adds one Function (preferring one a top mixed
    # document section mentions). Same top_k and budget. Ignored with labels.
    intent: Literal["implementation"] | None = None


class ScoredNode(BaseModel):
    node: NodeRecord
    score: float
    match: Literal["fts", "vector", "graph"]


class TextExcerpt(BaseModel):
    """Exact partial STRING evidence; offsets are Unicode character positions."""

    node_id: str
    property: str
    text: str
    offset: int
    end: int  # exclusive
    total_chars: int
    sha256: str  # compatible with get_context(text_sha256=...)


class RetrievalMetadata(BaseModel):
    token_estimate: int = 0  # context text only, ceil(UTF-8 bytes / 4) unless token_estimator says otherwise
    # How the estimates were counted (GragConfig.token_estimator). Not serialized:
    # the MCP footer names a non-default estimator; REST callers chose it in config.
    token_estimator: Literal["bytes", "hex"] = Field(default="bytes", exclude=True)
    # Measured on the serving transport: REST/Python bound the larger of compact
    # JSON and MCP text; MCP bounds only the text its caller receives.
    response_token_estimate: int = 0
    included_node_ids: list[str] = Field(default_factory=list)
    truncated: bool = False
    omitted_nodes: int = 0
    omitted_edges: int = 0
    omitted_properties: int = 0  # on included records; values are never clipped
    expansion_limited: bool = False  # path enumeration reached its cap
    freshness: FreshnessReport = Field(default_factory=FreshnessReport)
    text_excerpts: list[TextExcerpt] = Field(default_factory=list)
    evidence_policy: EvidenceMode | None = None
    # Distinct encountered exclusions, including a bounded unfiltered FTS
    # recount on search. Vector-only hidden matches and matches outside that
    # lexical shortlist may be uncounted; zero is not proof of absence.
    excluded_evidence: int = 0


class SearchResponse(RetrievalMetadata):
    seeds: list[ScoredNode] = Field(default_factory=list)
    subgraph: Subgraph = Field(default_factory=Subgraph)  # budgeted seeds + expansion
    context: str = ""  # token-budgeted serialization, ready for prompt injection
    # Nodes still awaiting an embedding after this search (the query path
    # embeds at most config.max_embed_per_search synchronously). > 0 means
    # vector recall improves as later searches drain the backlog.
    pending_embeddings: int = 0
    # None when vector search ran normally (or the query was empty). "off"
    # when no embedder is configured for this server process — search is
    # FTS-only and pending_embeddings is always 0, which otherwise looks
    # identical to "fully embedded." "error" when an embedder is configured
    # but the vector path raised (bad install, bad config) and silently
    # degraded to FTS-only for this call.
    vector_status: Literal["off", "error"] | None = None
    # "refreshing" when the serving process detected that an indexed checkout
    # changed (new commit, edited files) and queued an incremental re-ingest;
    # this answer came from the graph as it was, the next one sees the update.
    index_status: Literal["refreshing"] | None = None
    # Distinct eligible candidate nodes per label before fusion, at most eight
    # labels: requested labels with their zeros first, otherwise labels with hits.
    # label_hits_omitted counts labels not listed; an omitted label is unknown, not
    # zero. Only an explicit zero says no record of that label matched, and that
    # never proves the label is empty or certifies a claim.
    label_hits: dict[str, int] = Field(default_factory=dict)
    label_hits_omitted: int = 0
    # Only when SearchRequest.similarity: seed ID -> cosine similarity between the
    # query and the seed's embedding text. Seeds the vector modality did not
    # return are absent. Added after measurement, so token estimates exclude it.
    similarity: dict[str, float] | None = None
    similarity_model: str | None = None  # the embedding model that produced them
    # Only with SearchRequest.intent: seed ID -> why the pairing selection placed it.
    # Shown in the MCP footer's seeds; not serialized, so REST bytes are unchanged.
    selection: dict[str, str] | None = Field(default=None, exclude=True)

    @model_serializer(mode="wrap")
    def _omit_unrequested_similarity(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Absent unless requested, so ordinary replies keep their size and budget.
        data = handler(self)
        for name in ("similarity", "similarity_model"):
            if data.get(name) is None:
                data.pop(name, None)
        return data
    # Requested labels with no table in this graph, sorted. Distinct from a zero
    # in label_hits: a zero means the label exists but nothing matched, while an
    # unknown label means the scope itself is wrong (typo or wrong database).
    # Budget-trimmed from the end like label_hits; unknown_labels_omitted counts
    # the dropped entries, so the wrong-scope signal survives as a count.
    unknown_labels: list[str] = Field(default_factory=list)
    unknown_labels_omitted: int = 0


class ContextRequest(ReadPolicy):
    node_ids: list[str] = Field(max_length=64)
    hops: int = 1
    token_budget: int | None = Field(default=None, ge=MIN_RETRIEVAL_BUDGET, le=32_768)
    text_property: str | None = None  # page one STRING property on one node
    text_offset: int = Field(default=0, ge=0)  # Unicode character offset
    text_sha256: str | None = None  # refuse continuation if the text changed
    evidence: EvidenceMode = "current"
    history: bool = False
    history_before: int | None = Field(default=None, ge=1, le=2**63-1)
    revision: int | None = Field(default=None, ge=0, le=2**63-1)

    @model_validator(mode="after")
    def validate_text_page(self) -> ContextRequest:
        if (self.history or self.revision is not None) and len(self.node_ids) != 1:
            raise ValueError("history/revision requires exactly one node id")
        if self.history_before is not None and not self.history:
            raise ValueError("history_before requires history=true")
        if self.history and (self.revision is not None or self.text_property is not None):
            raise ValueError("history cannot be combined with revision or text paging")
        if self.text_property is not None:
            if not self.text_property or len(self.node_ids) != 1:
                raise ValueError(
                    "text_property requires exactly one node id and a property name"
                )
        elif self.text_offset or self.text_sha256 is not None:
            raise ValueError("text_offset/text_sha256 require text_property")
        return self


class TextPage(BaseModel):
    node_id: str
    property: str
    offset: int
    next_offset: int | None  # None at end; otherwise pass to text_offset
    total_chars: int
    sha256: str  # pass to text_sha256 when continuing


class ContextResponse(RetrievalMetadata):
    context: str
    subgraph: Subgraph = Field(default_factory=Subgraph)
    text_page: TextPage | None = None
    history: EvidenceHistory | None = None


class EvidenceHistoryEntry(BaseModel):
    sequence: int
    revision: str
    recorded_at: str
    source: str | None = None
    actor: str | None = None
    reason: str | None = None
    baseline: bool = False


class EvidenceHistory(BaseModel):
    node_id: str
    entries: list[EvidenceHistoryEntry] = Field(default_factory=list)
    next_before: int | None = None


class PackedContext(BaseModel):
    """Internal result of serialize.pack_context."""

    text: str
    token_estimate: int
    included_node_ids: list[str] = Field(default_factory=list)
    truncated: bool = False
    omitted_nodes: int = 0
    omitted_edges: int = 0
    omitted_properties: int = 0
    subgraph: Subgraph = Field(default_factory=Subgraph)
    text_excerpts: list[TextExcerpt] = Field(default_factory=list)


# --- ingestion ------------------------------------------------------------------


class IngestDocument(BaseModel):
    text: str
    source: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_file: str | None = None  # loader origin, including JSON/JSONL batches


class IngestRequest(BaseModel):
    documents: list[IngestDocument]
    label: str = "Chunk"
    chunk: bool = True
    chunk_size: int = 1200  # characters
    chunk_overlap: int = 150
    # Section-aware mode (grag.ingest.markdown): parse the heading hierarchy
    # into Document/Section nodes, chunk each section's body under it, and
    # link backtick-mentioned code symbols to the code graph. False keeps the
    # flat chunk loader.
    sections: bool = False
    sync_paths: list[str] = Field(default_factory=list)


class IngestResponse(BaseModel):
    label: str
    nodes_created: int  # chunk nodes written
    nodes_pruned: int = 0
    documents: int = 0  # sections mode: Document nodes written
    sections: int = 0  # sections mode: Section nodes written
    code_links: int = 0  # sections mode: MENTIONS_* edges to code symbols
    warnings: list[str] = Field(default_factory=list)


class CodeIngestRequest(BaseModel):
    paths: list[str]
    root: str | None = None
    replace_scope: bool = False
    calls: bool = True
    max_file_kb: int = Field(default=1024, ge=1, le=32_768)
    # Skip the database writes for files whose content (and parse options)
    # match the hash recorded at their last ingest. Reuse bounded owner-local
    # parse summaries, then resolve dependencies across the current scope.
    # False forces parsing and rewriting, bypassing parse reuse.
    incremental: bool = True


class CodeIngestResponse(BaseModel):
    repos: int = 0
    modules: int = 0
    classes: int = 0
    functions: int = 0
    constants: int = 0  # Named Go package constants with unevaluated source expressions
    module_calls: int = 0  # TerraformModuleCall nodes (Terraform `module` blocks)
    edges: int = 0
    nodes_pruned: int = 0
    edges_pruned: int = 0
    # files_parsed retains its historical count of successfully processed files,
    # including reused parses. files_reused is the subset served from the cache;
    # files_unchanged counts files whose graph writes were skipped.
    files_parsed: int = 0
    files_reused: int = 0
    files_unchanged: int = 0
    warnings: list[str] = Field(default_factory=list)


# --- background jobs ----------------------------------------------------------------

JobStatus = Literal["queued", "running", "done", "failed", "cancelled"]


class JobRecord(BaseModel):
    """One background ingest run (POST /api/jobs/...). Kept in memory for the
    life of the serving process; ``result`` is the ingest response model dump."""

    id: str
    kind: str  # "ingest_code" | "ingest"
    status: JobStatus = "queued"
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None


# --- UI -------------------------------------------------------------------------


class GraphStats(BaseModel):
    node_count: int = 0
    edge_count: int = 0
    labels: dict[str, int] = Field(default_factory=dict)


class GraphSample(BaseModel):
    subgraph: Subgraph = Field(default_factory=Subgraph)
    stats: GraphStats = Field(default_factory=GraphStats)
    freshness: FreshnessReport = Field(default_factory=FreshnessReport)
