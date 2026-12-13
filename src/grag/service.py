"""Facade over the core/retrieval/ingest modules — the single entry point used
by the REST layer, the MCP server, and the CLI.

Method signatures are frozen. Implementations delegate to module functions
lazily, so this facade works from Wave 0 onward: a method whose module has not
landed yet raises GragError("not implemented") instead of ImportError.
"""

from __future__ import annotations

import functools
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Concatenate, Literal, ParamSpec, TypeVar

from pydantic import BaseModel

from grag.config import GragConfig
from grag.core.engine import (
    Engine,
    EngineResult,
    drop_internal_rows,
    extract_subgraph,
    is_internal_label,
)
from grag.core.errors import (
    FreshnessError,
    GragError,
    NotFoundError,
    ReadOnlyViolation,
    ResourceLimitError,
    SchemaError,
    ShutdownError,
)
from grag.core.ident import validate_identifier
from grag.core.limits import (
    MAX_ACTIVE_OPERATIONS,
    MAX_RESPONSE_BYTES,
    check_size,
    json_bytes,
    validate_request,
    work_budget,
)
from grag.core.types import (
    CodeIngestRequest,
    CodeIngestResponse,
    ContextRequest,
    ContextResponse,
    DefineSchemaRequest,
    FreshnessMode,
    FreshnessReport,
    GraphSample,
    GraphStats,
    IngestRequest,
    IngestResponse,
    JobRecord,
    MutationSummary,
    QueryRequest,
    QueryResponse,
    ReadPolicy,
    SchemaDetail,
    SchemaDocument,
    SearchRequest,
    SearchResponse,
    Subgraph,
    UpsertEdgesRequest,
    UpsertNodesRequest,
    merge_subgraphs,
)
from grag.memory_view import MemoryList, MemoryListRequest

if TYPE_CHECKING:
    from grag.embedworker import EmbedWorker
    from grag.jobs import JobManager
    from grag.refresh import CodeIndexRefresher

log = logging.getLogger(__name__)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _operation(fn: Callable[Concatenate[GragService, _P], _R]) -> Callable[Concatenate[GragService, _P], _R]:
    @functools.wraps(fn)
    def wrapped(self: GragService, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        for value in (*args, *kwargs.values()):
            if isinstance(value, BaseModel):
                validate_request(value)
        with self.operation():
            if fn.__name__ in {"cypher_query", "search_knowledge", "get_context", "describe_schema", "graph_sample", "graph_full"}:
                with work_budget():
                    result = fn(self, *args, **kwargs)
                    json_bytes(result, MAX_RESPONSE_BYTES, "response_bytes")
                    return result
            result = fn(self, *args, **kwargs)
            json_bytes(result, MAX_RESPONSE_BYTES, "response_bytes")
            return result
    return wrapped

# Write keywords rejected on the read-only cypher_query path. Guardrail, not a
# security boundary — the LLM contract steers writes to the upsert tools.
# Matching runs on the statement with string literals and comments blanked
# out, so a read like WHERE n.title = 'Set Theory' doesn't trip it.
_LITERALS = re.compile(
    r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|//[^\n]*|/\*.*?\*/", re.DOTALL
)
_WRITE_PATTERN = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|DROP|ALTER|COPY|INSTALL|LOAD|UNINSTALL|BEGIN|COMMIT|ROLLBACK|CHECKPOINT)\b",
    re.IGNORECASE,
)
# CALL procedures with side effects (CREATE_VECTOR_INDEX, DROP_FTS_INDEX, ...)
# slip past the keyword pattern — underscores are word chars, so \bCREATE\b
# doesn't match inside them. CALL is allowed only for known read procedures.
_READ_CALL = re.compile(
    r"\bCALL\s+(?:QUERY_[A-Z_]*|TABLE_INFO|SHOW_TABLES|CURRENT_SETTING|DB_VERSION)\b",
    re.IGNORECASE,
)
_ANY_CALL = re.compile(r"\bCALL\b", re.IGNORECASE)
_LIMIT_PATTERN = re.compile(r"\bLIMIT\b", re.IGNORECASE)
_UNION_PATTERN = re.compile(r"\bUNION\b", re.IGNORECASE)


def _assert_read_only(cypher: str) -> None:
    scrubbed = _LITERALS.sub(" ", cypher)
    violates = _WRITE_PATTERN.search(scrubbed) is not None
    if not violates:
        violates = any(
            not _READ_CALL.match(scrubbed, m.start())
            for m in _ANY_CALL.finditer(scrubbed)
        )
    if violates:
        raise ReadOnlyViolation(
            "cypher_query is read-only; the statement contains a write keyword.",
            hint="Use define_schema / upsert_nodes / upsert_edges for writes.",
        )


def _with_limit(cypher: str, limit: int) -> str:
    """Append a LIMIT unless the statement already bounds itself. The caller
    passes limit+1 so one extra row proves truncation without materializing
    the full result set. UNION is left alone: an appended LIMIT would bind to
    the last branch only."""
    scrubbed = _LITERALS.sub(" ", cypher)
    if _LIMIT_PATTERN.search(scrubbed) or _UNION_PATTERN.search(scrubbed):
        return cypher
    return cypher.rstrip().rstrip(";") + f"\nLIMIT {limit}"


def _not_implemented(module: str) -> GragError:
    return GragError(
        f"Module '{module}' is not implemented yet.",
        hint="This facade method is frozen; the module lands in a later build wave.",
    )


class GragService:
    def __init__(self, config: GragConfig | None = None):
        self.config = config or GragConfig.from_env()
        self.engine = Engine(self.config)
        self.embed_worker: EmbedWorker | None = None
        # Background ingest jobs (POST /api/jobs/...), created lazily.
        self._jobs: JobManager | None = None
        self._lifecycle = threading.Condition(threading.RLock())
        self._jobs_lock = self._lifecycle
        self._closing = False
        self._closed = False
        self._active_operations = 0
        self._operation_local = threading.local()
        self._shutdown_done = threading.Event()
        self._shutdown_error: str | None = None
        # Drift detector for indexed checkouts (serving processes only).
        self.refresher: CodeIndexRefresher | None = None
        # Push-brief directories this owner refreshes after memory writes
        # (serving processes only; see enable_brief_refresh).
        self.brief_targets: set[Path] = set()
        self._brief_refresh = False
        self._brief_pending = False
        self._brief_unmarked: set[Path] = set()  # targets whose stale mark could not be written
        self._brief_lock = threading.Lock()

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Keep the engine alive for an accepted operation, including nested calls."""
        with self._lifecycle:
            depth = getattr(self._operation_local, "depth", 0)
            if self._closing and not depth:
                raise ShutdownError()
            if not depth:
                check_size("active_operations", self._active_operations + 1, MAX_ACTIVE_OPERATIONS)
                self._active_operations += 1
            self._operation_local.depth = depth + 1
        try:
            yield
        finally:
            with self._lifecycle:
                self._operation_local.depth -= 1
                if not depth:
                    self._active_operations -= 1
                    self._lifecycle.notify_all()

    def begin_shutdown(self) -> None:
        """Stop admission once; drain asynchronously without invalidating live work."""
        with self._lifecycle:
            if self._closing:
                return
            self._closing = True
            # Keep the process alive if native work outlasts the grace period.
            # Interpreter exit must not tear down an engine under a daemon worker.
            threading.Thread(target=self._drain_and_close, name="grag-shutdown", daemon=False).start()

    def close(self, timeout: float = 10.0) -> dict:
        """Wait up to timeout seconds, returning an explicit shutdown outcome.

        A timed-out drain retains the engine and closes it when accepted work
        exits. No thread is killed and no active native connection is closed.
        Repeated calls wait on the same shutdown; status remains inspectable.
        """
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Shutdown timeout must be finite and non-negative.")
        self.begin_shutdown()
        if not getattr(self._operation_local, "depth", 0):
            self._shutdown_done.wait(timeout)
        result = self.shutdown_status()
        result["timed_out"] = result["state"] == "draining"
        if result["timed_out"] and timeout > 0:
            log.warning("Shutdown still draining; database remains open: %s", result)
        return result

    def shutdown_status(self) -> dict:
        with self._lifecycle:
            jobs = self._jobs.shutdown_status() if self._jobs else {"active": [], "cancelled": [], "failed": []}
            return {
                "state": "closed" if self._closed else "error" if self._shutdown_error else "draining" if self._closing else "open",
                "engine_closed": self._closed,
                "active_operations": self._active_operations,
                "jobs": jobs,
                "embedding_running": self.embed_worker is not None and self.embed_worker.running,
                "error": self._shutdown_error,
            }

    def _drain_and_close(self) -> None:
        try:
            if self.refresher is not None:
                self.refresher.close()
            jobs, worker = self._jobs, self.embed_worker
            if jobs is not None:
                jobs.shutdown(wait=False)
            if worker is not None:
                worker.stop(timeout=0)
            if jobs is not None:
                jobs.shutdown(wait=True)
            if worker is not None:
                worker.stop(timeout=None)
            with self._lifecycle:
                self._lifecycle.wait_for(lambda: self._active_operations == 0)
            self.engine.close()
            with self._lifecycle:
                self.embed_worker = None
                self._closed = True
            log.info("Database shutdown complete: %s", self.config.db_path)
        except Exception as exc:
            with self._lifecycle:
                self._shutdown_error = f"{type(exc).__name__}: {exc}"
            log.exception("Database shutdown failed: %s", self.config.db_path)
        finally:
            self._shutdown_done.set()

    # -- background embedding -------------------------------------------------------

    def start_background_embedding(self) -> bool:
        """Attach an EmbedWorker so ingests/searches never embed inline.

        No-op (False) without an embedder. Serving processes call this via
        ServiceRegistry; one-shot CLI commands keep the synchronous path.
        """
        with self._lifecycle:
            if self._closing:
                raise ShutdownError()
            if self.config.embedder is None:
                return False
            if self.embed_worker is None:
                from grag.embedworker import EmbedWorker

                worker = EmbedWorker(self.engine, self.config)
                self.engine.embed_worker = worker  # type: ignore[attr-defined]
                worker.start()
                self.embed_worker = worker
        return True

    def embedding_status(self) -> dict | None:
        return None if self.embed_worker is None else self.embed_worker.status()

    # -- push-brief refresh -----------------------------------------------------------

    def enable_brief_refresh(self) -> None:
        """Refresh known push-brief directories after committed memory writes from any
        surface (REST, MCP, CLI through this owner). Directories are learned from
        hook events' cwd, writes' anchor roots and a database kept in a checkout's
        .grag folder. A refresh runs in the background and never changes a write's
        reply; its failure leaves the brief's stale mark for the next hook."""
        from grag.brief import brief_dir

        self._brief_refresh = True
        db = self.config.db_path
        if db is not None and str(db) != ":memory:":
            target = brief_dir(Path(db).expanduser().resolve().parent)
            if target is not None:
                self.brief_targets.add(target)

    def note_brief_target(self, target: Path | None) -> None:
        if target is not None and self._brief_refresh:
            self.brief_targets.add(target)

    def _after_memory_write(self, req: UpsertNodesRequest) -> None:
        from grag.brief import MEMORY_LABELS, brief_dir, mark_stale

        if not self._brief_refresh or not any(node.label in MEMORY_LABELS for node in req.nodes):
            return
        for root in req.anchor_roots:
            self.note_brief_target(brief_dir(root))
        if not self.brief_targets:
            return
        for target in list(self.brief_targets):
            try:
                mark_stale(target)
            except OSError:
                # The write stands. Without a mark only this owner knows; sync anyway.
                log.warning("could not mark the push brief at %s stale", target, exc_info=True)
                with self._brief_lock:
                    self._brief_unmarked.add(target)
        with self._brief_lock:
            if self._brief_pending:
                return
            self._brief_pending = True
        threading.Thread(target=self._refresh_briefs, name="grag-brief-refresh", daemon=True).start()

    def _refresh_briefs(self) -> None:
        from grag.brief import reconcile
        from grag.client import GraphClient

        time.sleep(0.2)  # coalesce a burst of writes into one sync
        with self._brief_lock:
            self._brief_pending = False
        if self._closing:
            return
        client = GraphClient(self.config)
        client.service = self
        for target in list(self.brief_targets):
            with self._brief_lock:
                force = target in self._brief_unmarked
                self._brief_unmarked.discard(target)
            error = reconcile(client, target, force=force)
            if error and force:
                with self._brief_lock:
                    self._brief_unmarked.add(target)
            if error:
                log.warning("push brief refresh failed for %s: %s (the next hook retries)", target, error)

    # -- code-index auto refresh ---------------------------------------------------

    def enable_auto_refresh(self) -> None:
        """Enable demand-driven source verification and refresh (see grag.refresh)."""
        with self._lifecycle:
            if self._closing:
                raise ShutdownError()
            if self.refresher is None:
                from grag.refresh import CodeIndexRefresher

                self.refresher = CodeIndexRefresher(
                    self, interval=self.config.auto_refresh_interval_s
                )

    @_operation
    def read_freshness(self, policy: ReadPolicy | None = None) -> FreshnessReport:
        policy = policy or ReadPolicy()
        if self.refresher is not None:
            return self.refresher.read(policy)
        report = FreshnessReport(status="disabled")
        if policy.freshness == "require":
            raise FreshnessError(
                "Code-index freshness checking is disabled.", freshness=report.model_dump(),
                hint="Enable auto-refresh or explicitly use freshness='allow_stale'.",
            )
        return report

    def refresh_status(self, *, detail: bool = False) -> dict | None:
        return None if self.refresher is None else self.refresher.status(detail=detail)

    # -- background jobs -----------------------------------------------------------

    @property
    def jobs(self) -> JobManager:
        with self._jobs_lock:
            if self._closing:
                raise ShutdownError()
            if self._jobs is None:
                from grag.jobs import JobManager

                self._jobs = JobManager()
            return self._jobs

    # -- schema ---------------------------------------------------------------

    @_operation
    def describe_schema(
        self, *, freshness: FreshnessMode = "allow_stale", freshness_timeout_ms: int = 5000,
        detail: SchemaDetail = "full", if_revision: str | None = None,
    ) -> SchemaDocument:
        try:
            from grag.core.schema import build_schema_document
        except ImportError:
            raise _not_implemented("grag.core.schema") from None
        report = self.read_freshness(ReadPolicy(freshness=freshness, freshness_timeout_ms=freshness_timeout_ms))
        doc = build_schema_document(self.engine, self.config, detail=detail, if_revision=if_revision)
        doc.freshness = report
        return doc

    @_operation
    def define_schema(self, req: DefineSchemaRequest, *, detail: SchemaDetail = "full") -> SchemaDocument:
        try:
            from grag.core.mutate import define_schema
        except ImportError:
            raise _not_implemented("grag.core.mutate") from None
        doc = define_schema(self.engine, self.config, req, detail=detail)
        doc.freshness = self.read_freshness()
        return doc

    # -- mutation --------------------------------------------------------------

    @_operation
    def upsert_nodes(self, req: UpsertNodesRequest) -> MutationSummary:
        try:
            from grag.core.mutate import upsert_nodes
        except ImportError:
            raise _not_implemented("grag.core.mutate") from None
        summary = upsert_nodes(self.engine, self.config, req)
        if self.embed_worker is not None and not summary.replayed:
            self.embed_worker.wake()
        if not summary.replayed:
            self._after_memory_write(req)
        return summary

    @_operation
    def upsert_edges(self, req: UpsertEdgesRequest) -> MutationSummary:
        try:
            from grag.core.mutate import upsert_edges
        except ImportError:
            raise _not_implemented("grag.core.mutate") from None
        return upsert_edges(self.engine, self.config, req)

    # -- query ------------------------------------------------------------------

    @_operation
    def cypher_query(self, req: QueryRequest) -> QueryResponse:
        _assert_read_only(req.cypher)
        if ";" in _LITERALS.sub(" ", req.cypher).strip().removesuffix(";"):
            raise SchemaError("cypher_query accepts one statement per call.")
        freshness = self.read_freshness(req)
        limit = req.limit or self.config.default_query_limit
        limit = max(1, min(limit, self.config.max_query_limit))
        # Hide internal tables (_grag_tables & friends): a generic MATCH (n)
        # spans them, but they are not part of the user's data model. The
        # filter runs after the pushed-down LIMIT, so on a bare MATCH (n) a
        # few internal rows can consume result budget — truncated stays the
        # signal that more rows exist.
        result = drop_internal_rows(
            self.engine.execute(_with_limit(req.cypher, limit + 1), max_rows=limit + 1)
        )
        truncated = len(result.rows) > limit
        rows = result.rows[:limit]
        from grag.core.revisions import annotate_revisions

        rows = annotate_revisions(rows)
        sub = extract_subgraph(EngineResult(result.columns, rows), self._pk_map)
        return QueryResponse(
            columns=result.columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            subgraph=sub,
            freshness=freshness,
        )

    def _pk_map(self) -> dict[str, str] | None:
        try:
            from grag.core.schema import pk_map
        except ImportError:
            return None
        return pk_map(self.engine)

    # -- retrieval -----------------------------------------------------------------

    @_operation
    def search_knowledge(self, req: SearchRequest, *, surface: Literal["rest", "mcp"] = "rest") -> SearchResponse:
        try:
            from grag.retrieval.search import search_knowledge
        except ImportError:
            raise _not_implemented("grag.retrieval.search") from None
        req.hops = max(0, min(req.hops, self.config.max_hops))
        freshness = self.read_freshness(req)
        with self._compact_ids(surface):
            return search_knowledge(
                self.engine, self.config, req, freshness=freshness,
                index_status="refreshing" if freshness.status == "refreshing" else None,
                surface=surface,
            )

    @_operation
    def get_context(self, req: ContextRequest, *, surface: Literal["rest", "mcp"] = "rest") -> ContextResponse:
        try:
            from grag.retrieval.context import get_context
        except ImportError:
            raise _not_implemented("grag.retrieval.context") from None
        req.hops = max(0, min(req.hops, self.config.max_hops))
        freshness = self.read_freshness(req)
        with self._compact_ids(surface):
            return get_context(self.engine, self.config, req, freshness=freshness, surface=surface)

    def _compact_ids(self, surface: str) -> AbstractContextManager[None]:
        from grag.retrieval.compact_ids import active, aliases, repo_keys

        if surface != "mcp" or not self.config.mcp_compact_ids:
            return nullcontext()
        return active(aliases(repo_keys(self.engine)))

    @_operation
    def compact_repo_keys(self) -> list[str]:
        """Repository keys an MCP alias may expand to; empty when compact IDs are off."""
        from grag.retrieval.compact_ids import repo_keys

        return repo_keys(self.engine) if self.config.mcp_compact_ids else []

    # -- ingestion --------------------------------------------------------------------

    @_operation
    def ingest(self, req: IngestRequest) -> IngestResponse:
        try:
            from grag.ingest.loaders import ingest_documents
        except ImportError:
            raise _not_implemented("grag.ingest.loaders") from None
        return ingest_documents(self.engine, self.config, req)

    @_operation
    def ingest_code(self, req: CodeIngestRequest) -> CodeIngestResponse:
        try:
            from grag.ingest.code import ingest_code
        except ImportError:
            raise _not_implemented("grag.ingest.code") from None
        response = ingest_code(self.engine, self.config, req)
        if self.refresher is not None:
            self.refresher.invalidate()
        return response

    # -- background ingest jobs ---------------------------------------------------------

    def submit_ingest_code(self, req: CodeIngestRequest) -> JobRecord:
        """Queue ingest_code on the service's job thread; poll with get_job."""
        validate_request(req)
        req = req.model_copy(deep=True)
        return self.jobs.submit(
            "ingest_code", lambda: self.ingest_code(req), req.model_dump()
        )

    def submit_ingest(self, req: IngestRequest) -> JobRecord:
        validate_request(req)
        req = req.model_copy(deep=True)
        params = req.model_dump(exclude={"documents"})
        params["documents"] = len(req.documents)
        return self.jobs.submit("ingest", lambda: self.ingest(req), params)

    def get_job(self, job_id: str) -> JobRecord:
        with self._lifecycle:
            job = self._jobs.get(job_id) if self._jobs else None
        if job is None:
            raise NotFoundError(
                f"No job with id {job_id!r}.",
                hint="Jobs live in memory for the serving process; list them via "
                "GET /api/jobs.",
            )
        return job

    def list_jobs(self, limit: int = 50) -> list[JobRecord]:
        with self._lifecycle:
            jobs = self._jobs.list(min(200, max(1, limit))) if self._jobs else []
            json_bytes({"jobs": [j.model_dump(mode="json") for j in jobs]}, MAX_RESPONSE_BYTES, "response_bytes")
            return jobs

    # -- ui -----------------------------------------------------------------------------

    @_operation
    def list_memories(self, req: MemoryListRequest) -> MemoryList:
        from grag.memory_view import list_memories

        return list_memories(self.engine, self.config, req, self.read_freshness(req))

    @_operation
    def graph_sample(
        self, limit: int = 200, label: str | None = None, *,
        freshness: FreshnessMode = "allow_stale", freshness_timeout_ms: int = 5000,
    ) -> GraphSample:
        report = self.read_freshness(ReadPolicy(freshness=freshness, freshness_timeout_ms=freshness_timeout_ms))
        limit = max(1, min(limit, self.config.max_query_limit))
        safe_label = validate_identifier(label, "node label") if label else None
        if safe_label:
            known_labels = {table.name for table in self.describe_schema().node_tables}
            if safe_label not in known_labels:
                raise SchemaError(
                    f"Unknown node label {safe_label!r}.",
                    hint=f"Available node labels: {sorted(known_labels)}.",
                )
        pattern = f"(n:{safe_label})" if safe_label else "(n)"
        pk_map = self._pk_map()
        sub = extract_subgraph(
            self.engine.execute(f"MATCH {pattern} RETURN n LIMIT {limit}"),
            pk_map,
        )
        try:
            if safe_label:
                # Label-scoped: only the 1-hop neighborhood of matching nodes,
                # so a label view shows that label *and its relationships*
                # instead of the whole graph's edges (the leaky-merge papercut).
                rels = self.engine.execute(
                    f"MATCH (a:{safe_label})-[r]-(b) RETURN a, r, b LIMIT {limit}"
                )
            else:
                rels = self.engine.execute(
                    f"MATCH (a)-[r]->(b) RETURN a, r, b LIMIT {limit}"
                )
            sub = merge_subgraphs(sub, extract_subgraph(rels, pk_map))
        except ResourceLimitError:
            raise
        except GragError:
            pass  # no rel tables yet
        nodes = [n for n in sub.nodes if not is_internal_label(n.label)]
        kept = {n.id for n in nodes}
        sub = Subgraph(
            nodes=nodes,
            edges=[
                e
                for e in sub.edges
                if not is_internal_label(e.type)
                and e.source in kept
                and e.target in kept
            ],
        )
        return GraphSample(subgraph=sub, stats=self._stats(), freshness=report)

    @_operation
    def graph_full(
        self, *, freshness: FreshnessMode = "allow_stale", freshness_timeout_ms: int = 5000,
    ) -> GraphSample:
        """Every user node and edge, subject to normal reply/work limits.

        Unlike ``graph_sample`` this ignores ``max_query_limit`` on purpose:
        this read requests the entire graph, not a window into it. Internal
        ``_``-prefixed tables are dropped. Large SVG exports use the separate
        disk-spooled topology download at ``/api/graph/export``.
        """
        report = self.read_freshness(ReadPolicy(freshness=freshness, freshness_timeout_ms=freshness_timeout_ms))
        pk_map = self._pk_map()
        sub = extract_subgraph(self.engine.execute("MATCH (n) RETURN n"), pk_map)
        try:
            rels = self.engine.execute("MATCH (a)-[r]->(b) RETURN a, r, b")
            sub = merge_subgraphs(sub, extract_subgraph(rels, pk_map))
        except ResourceLimitError:
            raise
        except GragError:
            pass  # no rel tables yet
        nodes = [n for n in sub.nodes if not is_internal_label(n.label)]
        kept = {n.id for n in nodes}
        sub = Subgraph(
            nodes=nodes,
            edges=[
                e
                for e in sub.edges
                if not is_internal_label(e.type)
                and e.source in kept
                and e.target in kept
            ],
        )
        return GraphSample(subgraph=sub, stats=self._stats(), freshness=report)

    def _stats(self) -> GraphStats:
        try:
            from grag.core.schema import table_stats
        except ImportError:
            return GraphStats()
        return table_stats(self.engine)
