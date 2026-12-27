"""LadybugDB engine wrapper — the only module in grag that imports ladybug.

Threading model: embedded LadybugDB is single-writer. Writes go through
execute_write() (serialized on one connection); reads borrow pooled
connections. write_transaction() holds that writer across a complete DML
operation and routes same-thread reads through it; other readers keep seeing
committed data. All values returned to callers are plain python objects; raw
node/rel/path values are converted to contract models by the helpers below.

Verified LadybugDB value formats (see tests/test_engine_smoke.py):
    node: {"_ID": {"table": int, "offset": int}, "_LABEL": str, <props...>}
    rel:  {"_ID": {...}, "_SRC": {...}, "_DST": {...}, "_LABEL": str, <props...>}
    path: {"_NODES": [node...], "_RELS": [rel...]}
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import ladybug as lb

from grag.config import GragConfig
from grag.core.errors import (
    ConfigurationError,
    CypherError,
    GragError,
    QueryInterruptedError,
    ReadOnlyViolation,
    TransactionOutcomeUnknown,
)
from grag.core.ident import validate_identifier
from grag.core.limits import charge, charge_result
from grag.core.types import (
    EMB_CODE_PROP,
    EMB_FINGERPRINT_PROP,
    EMBEDDING_PROP,
    RESERVED_PREFIX,
    EdgeRecord,
    NodeRecord,
    SchemaDocument,
    Subgraph,
    make_node_id,
)
from grag.ingest.code_cache import ParseCache
from grag.native import (
    configure_query_timeout,
    connection_backend,
    prepare_native_runtime,
    prepare_parameters,
)

logger = logging.getLogger("grag")

# Never exposed inside NodeRecord.properties: internal identifiers and bulky
# vector payloads (retrieval reads vectors via explicit Cypher projections).
_HIDDEN_NODE_PROPS = {
    "_ID", "_LABEL", EMBEDDING_PROP, EMB_CODE_PROP, EMB_FINGERPRINT_PROP,
    "_index_options", "_index_generation", "_index_error",
}
_HIDDEN_REL_PROPS = {"_ID", "_LABEL", "_SRC", "_DST", "_document_owner"}


@dataclass
class EngineResult:
    columns: list[str]
    rows: list[list[Any]]

    def as_dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]

    def __len__(self) -> int:
        return len(self.rows)


class Engine:
    def __init__(self, config: GragConfig, *, _recover_wal: bool = False, _preserved: bool = False,
                 read_only: bool = False):
        self.config = config
        # Validate even model_copy/assignment overrides before opening any file.
        # Like native buffer sizing, this setting belongs to the engine lifetime.
        self._statement_timeout_ms = GragConfig(statement_timeout_ms=config.statement_timeout_ms).statement_timeout_ms
        self.read_only = read_only
        if read_only and (_recover_wal or not Path(config.db_path).is_file()):
            raise ConfigurationError("Read-only inspection requires an existing database file")
        # Private recovery-worker option: only used on a disposable copy whose
        # original DB/WAL/shadow files have already been preserved.
        self.wal_recovered = _recover_wal
        db_path = str(config.db_path)
        self._db_path: Path | None = None
        if db_path != ":memory:":
            self._db_path = Path(db_path)
            parent = self._db_path.parent
            parent_existed = parent.exists()
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not parent_existed and os.name != "nt":
                parent.chmod(0o700)
        # The first writable open by a newer LadybugDB rewrites the file's
        # storage version for good; keep the original files before it does.
        # Private _preserved: a recovery copy whose originals are already kept.
        self.storage_backup: Path | None = None
        prepare_native_runtime()
        if self._db_path is not None and not read_only and not (_recover_wal or _preserved):
            self.storage_backup = self._preserve_before_storage_upgrade(self._db_path)
        self._db = self._open_db(db_path, config)
        if not read_only:
            self._secure_database_files()
        self._write_conn = lb.Connection(self._db)
        self._write_lock = threading.RLock()
        # Conservative invalidation: any writer statement (including failed
        # statements) discards schema views. Readers never cache transactions.
        self.schema_cache: dict[str, SchemaDocument] = {}
        self._catalog_generation = 0
        self._prepared_catalog: dict[lb.Connection, int] = {}
        self._configured_timeouts: dict[lb.Connection, int] = {}
        self._transaction_owner: int | None = None
        self._transaction_failed = False
        self._writer_recovery_required = False
        # Serialize code-ingest planning as well as publishing. Parsing stays
        # outside the write transaction, so ordinary writes can still proceed.
        self.code_ingest_lock = threading.RLock()
        self.code_parse_cache = ParseCache()
        self._readers: queue.Queue = queue.Queue()
        self._readers_created = 0
        self._readers_lock = threading.Lock()
        # Idle WAL checkpoints (see _checkpoint_loop). The condition guards the
        # fields below; lock order is always _write_lock before it.
        self._checkpoint_idle_s = (
            0.0 if read_only or self._db_path is None else float(config.checkpoint_idle_s)
        )
        self._checkpoint_cv = threading.Condition()
        self._wal_dirty_since: float | None = None
        self._last_write = 0.0
        self._checkpointer: threading.Thread | None = None
        self._closing = False
        # LadybugDB 0.22 fixed cached-plan replays and 0.20.2+ has a kill switch
        # for them; older runtimes need eviction (see _clear_prepared_cache).
        try:
            self._set_timeout(self._write_conn, 0)
            self.plan_cache_safe = self._configure_plan_cache(self._write_conn)
            self._preload_extensions()
            if not read_only:
                if self._retire_native_vector_indexes():
                    # Retiring the extension index changes internal catalog
                    # tables. Finish that migration and start a fresh native
                    # session before any user writes can enter a new WAL.
                    self._run(self._write_conn, "CHECKPOINT", None)
                    self.close()
                    self._closing = False
                    self._db = self._open_db(db_path, config)
                    self._write_conn = lb.Connection(self._db)
                    self._set_timeout(self._write_conn, 0)
                    self.plan_cache_safe = self._configure_plan_cache(self._write_conn)
                    self._preload_extensions()
                self._stamp_version()
                self._rebuild_rehashed_indexes()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _preserve_before_storage_upgrade(path: Path) -> Path | None:
        from grag.recovery import (
            preserve_before_storage_upgrade,
            runtime_storage_version,
            storage_version,
        )

        found = storage_version(path)
        if found is None:
            return None
        current = runtime_storage_version()
        if found >= current:
            return None
        bundle = preserve_before_storage_upgrade(path, found, current)
        logger.warning(
            "LadybugDB %s upgrades %s from storage version %d to %d; older grag releases cannot open it "
            "afterwards. The original files are preserved in %s.",
            importlib.metadata.version("ladybug"), path, found, current, bundle,
        )
        return bundle

    def _open_db(self, db_path: str, config: GragConfig) -> lb.Database:
        """Strict replay on normal opens; lossy replay is confined to recovery copies."""
        from grag.recovery import is_replay_error

        prepare_native_runtime()
        kwargs: dict[str, Any] = {"buffer_pool_size": config.buffer_pool_size}
        if self.read_only:
            kwargs["read_only"] = True
        if self.wal_recovered:
            kwargs["throw_on_wal_replay_failure"] = False
        if config.wal_checkpoint_bytes and not self.read_only:
            kwargs["checkpoint_threshold"] = config.wal_checkpoint_bytes
        try:
            try:
                return lb.Database(db_path, **kwargs)
            except TypeError:
                kwargs.pop("buffer_pool_size")
                kwargs.pop("checkpoint_threshold", None)
                return lb.Database(db_path, **kwargs)
        except Exception as exc:
            if db_path == ":memory:" or not is_replay_error(str(exc)):
                raise
            legacy = (
                " GRAG_WAL_AUTO_RECOVER no longer enables destructive in-place recovery."
                if config.wal_auto_recover else ""
            )
            raise ConfigurationError(
                f"Database replay failed: {exc}",
                hint="Stop processes using this database, then run grag --db <file> recover "
                "to preserve its files and recover a separate copy. Do not delete the WAL "
                "or shadow file: committed writes may depend on them. Reindex only works "
                "after a database can open." + legacy,
            ) from exc

    def _retire_native_vector_indexes(self) -> bool:
        """Remove grag's derived HNSW indexes before exposing a writable engine.

        LadybugDB 0.20.2 can segfault when refilling invalidated embeddings in an
        existing HNSW index, even with one writer. Exact cosine retrieval uses
        the same stored vectors without native index maintenance. Do this on
        every writable open, including with embeddings disabled and on recovery
        copies; read-only inspection leaves the file untouched.
        """
        try:
            indexes = self._run(self._write_conn, "CALL SHOW_INDEXES() RETURN *", None).as_dicts()
        except GragError as exc:
            raise ConfigurationError(
                f"Cannot inspect native vector indexes before opening for writes: {exc}",
                hint="Keep the database and sidecars; verify the supported LadybugDB runtime.",
            ) from exc
        native = [idx for idx in indexes if str(idx["index_type"]).upper() == "HNSW"]
        # Validate the entire set before retiring anything. Never silently drop
        # externally managed indexes or permit their unsafe maintenance on writes.
        for idx in native:
            table, name = str(idx["table_name"]), str(idx["index_name"])
            if name != f"grag_vec__{table}" or idx["property_names"] != [EMBEDDING_PROP]:
                raise ConfigurationError(
                    f"Native vector index '{name}' on '{table}' is not managed by grag.",
                    hint="Native HNSW updates can crash this runtime. Preserve a backup and "
                    "have its owner remove this derived index before opening for writes; "
                    "read-only inspection remains available. Stored vectors need not be removed.",
                )
            validate_identifier(table)
            if not idx["extension_loaded"]:
                raise ConfigurationError(
                    f"Cannot retire native vector index '{name}': VECTOR extension is unavailable.",
                    hint="Restore the VECTOR extension matching the installed LadybugDB runtime "
                    "and retry. Keep the database and sidecars; do not delete stored data.",
                )
        for idx in native:
            table, name = str(idx["table_name"]), str(idx["index_name"])
            try:
                self._run(
                    self._write_conn,
                    f"CALL DROP_VECTOR_INDEX('{table}', '{name}')",
                    None,
                )
            except GragError as exc:
                raise ConfigurationError(
                    f"Cannot retire unsafe native vector index '{name}': {exc}",
                    hint="Keep the database and sidecars; resolve the index-removal error "
                    "before serving this database for writes.",
                ) from exc
            logger.warning(
                "Retired native vector index %s on %s; embeddings are preserved and "
                "semantic search uses exact cosine scoring.", name, table,
            )
        return bool(native)

    def _preload_extensions(self) -> None:
        """LOAD FTS and VECTOR once at startup so no operation path has to.

        Any table that has an FTS or HNSW index rejects reads, writes, and
        index maintenance while its extension is unloaded in the process
        ("Trying to insert into an index ... but its extension is not loaded").
        Loading per-path (search/write/vector) leaves gaps that only surface
        when a fresh process takes a different first path. Loading here covers
        every path uniformly.

        A failed LOAD is skipped unless an existing index needs the extension.
        The cache is keyed by LadybugDB's minor version, so after a minor
        upgrade (or on a new machine) a database with an FTS index finds its
        extension uncached; that one is INSTALLed here. Offline, the failure is
        logged and the affected operations report the unloaded extension.
        Extensions are scoped to the Database, so the write connection's LOAD
        covers the pooled read connections too.
        """
        needed: set[str] | None = None
        for name in ("FTS", "VECTOR"):
            try:
                self._run(self._write_conn, f"LOAD EXTENSION {name}", None)
                continue
            except GragError:
                pass
            if needed is None:
                needed = self._index_extensions()
            if name not in needed:
                continue
            logger.warning("Preparing %s extension for this database's indexes: first use may download "
                           "from extension.ladybugdb.com to ~/.lbdb/extension.", name)
            try:
                self._run(self._write_conn, f"INSTALL {name}", None)
                self._run(self._write_conn, f"LOAD EXTENSION {name}", None)
            except GragError as exc:
                logger.warning("%s extension is unavailable (%s); operations on its indexes will fail. "
                               "Run grag doctor --prepare while online.", name, exc.message)

    # First storage version whose string hash differs from 0.20.x's (LadybugDB#1092).
    _REHASHED_STORAGE_VERSION = 49
    _INDEX_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    # Some FTS extension builds list their compile-time jieba dictionary path
    # (a CI build directory) in SHOW_INDEXES; grag never sets it, so a replayed
    # definition must not pin that path.
    _FTS_BUILD_DEFAULTS = re.compile(r",\s*jieba_dict_dir\s*:=\s*'[^']*'")

    def _rebuild_rehashed_indexes(self) -> None:
        """Rebuild FTS indexes once after LadybugDB changed its string hash.

        LadybugDB 0.20.x placed non-ASCII strings under a different hash, and
        0.22 refuses those index entries (LadybugDB#1092): searching for a
        non-ASCII term, or updating a row whose indexed text holds one, fails
        until the index is rebuilt. FTS indexes are derived, so each is dropped
        and recreated from its own definition. The definitions are saved in
        _grag_meta before the first drop, and ``storage_version`` only after
        the last create, so an interrupted rebuild resumes on the next open.
        Primary-key indexes cannot be rebuilt in place: tables with non-ASCII
        keys are reported with the export/import remedy.
        """
        from grag.recovery import runtime_storage_version

        current = runtime_storage_version()
        if current < self._REHASHED_STORAGE_VERSION:
            return
        try:
            done = self._get_meta("storage_version")
            pending = json.loads(self._get_meta("storage_rebuild_pending") or "{}")
        except GragError:
            return  # no _grag_meta: version stamping already logged why
        if done is not None and int(done) >= self._REHASHED_STORAGE_VERSION:
            return
        indexes = self._run(self._write_conn, "CALL SHOW_INDEXES() RETURN *", None).as_dicts()
        fts = [idx for idx in indexes if str(idx["index_type"]).upper() == "FTS"]
        unavailable = ("The full-text indexes of %s were not rebuilt for LadybugDB %s (%s); they are "
                       "rebuilt on a later open. Run grag doctor --prepare while online.")
        runtime = importlib.metadata.version("ladybug")
        if any(not idx["extension_loaded"] for idx in fts):
            logger.warning(unavailable, self.config.db_path, runtime, "FTS extension not loaded")
            return
        existing = {f"{idx['table_name']}/{idx['index_name']}" for idx in fts}
        plan = dict(pending)
        for idx in fts:
            table, name = str(idx["table_name"]), str(idx["index_name"])
            definition = str(idx.get("index_definition") or "").strip().rstrip(";").strip()
            definition = self._FTS_BUILD_DEFAULTS.sub("", definition)
            if not definition.upper().startswith("CALL CREATE_FTS_INDEX("):
                columns = ", ".join(f"'{column}'" for column in idx["property_names"])
                definition = f"CALL CREATE_FTS_INDEX('{table}', '{name}', [{columns}])"
            plan[f"{table}/{name}"] = definition
        for key in list(plan):
            table, _, name = key.partition("/")
            if not (self._INDEX_NAME.fullmatch(table) and self._INDEX_NAME.fullmatch(name)):
                logger.warning("Skipped rebuilding FTS index %s on %s: unexpected name.", name, table)
                del plan[key]
        self._set_meta("storage_rebuild_pending", json.dumps(plan, sort_keys=True))
        try:
            for key, definition in sorted(plan.items()):
                table, _, name = key.partition("/")
                if key in existing:
                    self.execute_write(f"CALL DROP_FTS_INDEX('{table}', '{name}')")
                self.execute_write(definition)
        except GragError as exc:
            logger.warning(unavailable, self.config.db_path, runtime, exc.message)
            return
        finally:
            self._catalog_generation += 1
        for table in self._non_ascii_key_tables():
            logger.warning(
                "Table %s in %s has non-ASCII STRING primary keys indexed by LadybugDB 0.20.x; looking "
                "them up fails until the table is rebuilt: grag export, then grag import into a new "
                "--db file.", table, self.config.db_path)
        self._set_meta("storage_version", str(current))
        self._set_meta("storage_rebuild_pending", "{}")
        if plan:
            logger.warning("Rebuilt %d full-text index(es) of %s for LadybugDB %s.", len(plan),
                           self.config.db_path, runtime)

    def _non_ascii_key_tables(self) -> list[str]:
        tables = self._run(self._write_conn, "CALL SHOW_TABLES() RETURN name, type", None).rows
        found = []
        for table, kind in tables:
            if kind != "NODE" or not self._INDEX_NAME.fullmatch(str(table)):
                continue
            info = self._run(self._write_conn, f"CALL TABLE_INFO('{table}') RETURN *", None).as_dicts()
            key = next((col for col in info if col.get("primary key")), None)
            if key is None or str(key["type"]) != "STRING":
                continue
            count = self._run(self._write_conn, f"MATCH (n:`{table}`) WHERE regexp_matches(n.`{key['name']}`, "
                              "'[^[:ascii:]]') RETURN count(*)", None).rows[0][0]
            if count:
                found.append(str(table))
        return found

    def _index_extensions(self) -> set[str]:
        """Extensions the database's existing indexes need (FTS, VECTOR)."""
        try:
            indexes = self._run(self._write_conn, "CALL SHOW_INDEXES() RETURN *", None).as_dicts()
        except GragError:
            return set()
        kinds = {"FTS": "FTS", "HNSW": "VECTOR"}
        return {kinds[str(idx["index_type"]).upper()] for idx in indexes
                if str(idx["index_type"]).upper() in kinds}

    # -- version stamp ---------------------------------------------------------

    _META_KV_TABLE = "_grag_meta"

    def _stamp_version(self) -> None:
        """Record which grag versions have touched this database.

        ``_grag_meta`` holds ``created_version`` (grag version at first stamp;
        "unknown" for databases that predate stamping) and ``newest_version``
        (highest grag version that has opened the file). When the database was
        last written by a *newer* grag than the one running, warn: an older
        runtime may misread structures a newer version introduced. Best-effort
        throughout — a stamp failure must never block opening the database.
        """
        from grag import __version__

        try:
            res = self._run(self._write_conn, "CALL SHOW_TABLES() RETURN *", None)
            tables = {str(row[1]) for row in res.rows}
            if self._META_KV_TABLE not in tables:
                self._run(
                    self._write_conn,
                    f"CREATE NODE TABLE {self._META_KV_TABLE}"
                    "(key STRING PRIMARY KEY, value STRING)",
                    None,
                )
                created = __version__ if len(tables) == 0 else "unknown"
                self._set_meta("created_version", created)
            newest = self._get_meta("newest_version")
            if newest is not None and _version_tuple(newest) > _version_tuple(
                __version__
            ):
                logger.warning(
                    "Database %s was last written by grag %s; you are running "
                    "grag %s. Upgrade gragdb (pip install -U gragdb) to avoid "
                    "compatibility issues.",
                    self.config.db_path,
                    newest,
                    __version__,
                )
            elif newest is None or _version_tuple(newest) < _version_tuple(
                __version__
            ):
                self._set_meta("newest_version", __version__)
        except GragError:
            logger.debug("version stamp skipped for %s", self.config.db_path)

    def _get_meta(self, key: str) -> str | None:
        res = self._run(
            self._write_conn,
            f"MATCH (m:{self._META_KV_TABLE} {{key: $k}}) RETURN m.value",
            {"k": key},
        )
        return str(res.rows[0][0]) if res.rows and res.rows[0][0] is not None else None

    def _set_meta(self, key: str, value: str) -> None:
        # MERGE: evict the cached plan first (see execute_write) or a second
        # _set_meta for the same table takes the CREATE branch and raises
        # duplicate-PK. This runs on the write conn directly (init-time, may be
        # inside the write lock) rather than via execute_write.
        cypher = (
            f"MERGE (m:{self._META_KV_TABLE} {{key: $k}}) "
            "ON CREATE SET m.value = $v ON MATCH SET m.value = $v"
        )
        self._clear_prepared_write_cache()
        self._run(self._write_conn, cypher, {"k": key, "v": value})
        self._note_write()

    # -- execution -------------------------------------------------------------

    def execute(
        self, cypher: str, params: dict[str, Any] | None = None, *, max_rows: int | None = None,
        read_only: bool = False,
    ) -> EngineResult:
        """Run a read query on a pooled connection.

        Pass ``read_only`` for caller-supplied Cypher: LadybugDB then refuses
        writes itself (see _run_read_only). A pooled connection can otherwise
        write, outside the write lock.

        LadybugDB/ladybug#877 showed re-executed parameterized reads (joins,
        ORDER BY, LIMIT/top-k — which covers QUERY_FTS_INDEX and
        QUERY_VECTOR_INDEX, grag's seed shapes) replaying the first execution's
        rows: the FTS seed query text is identical for every search on a table,
        so a warm reader pool would answer every search with the first one's
        results. LadybugDB 0.22 fixed that; on 0.20.2+ the engine disables the
        plan cache on every connection and, on older runtimes, evicts the
        prepared statements before each read. See tests/test_read_staleness.py.
        """
        if self._transaction_owner == threading.get_ident():
            if read_only:
                raise CypherError("Read-only queries cannot run inside a write transaction.")
            # Introspection and endpoint checks in a mutation must see the
            # transaction's own writes on the same connection.
            return self.execute_write(cypher, params)
        conn = self._borrow_reader()
        reusable = True
        try:
            self._clear_prepared_cache(conn)
            if not read_only:
                return self._run(conn, cypher, params, max_rows=max_rows)
            try:
                return self._run_read_only(conn, cypher, params, max_rows=max_rows)
            finally:
                reusable = self._end_read_only(conn)
        finally:
            if reusable:
                self._readers.put(conn)
            else:
                self._discard_reader(conn)

    # An unused parameter routes the text through LadybugDB's prepare step,
    # which accepts exactly one statement. Without parameters the driver runs
    # "a; b" as written, and a COMMIT in it would end the read-only transaction.
    _SINGLE_STATEMENT: ClassVar[dict[str, Any]] = {"_grag_single_statement": True}

    def _run_read_only(
        self, conn: lb.Connection, cypher: str, params: dict[str, Any] | None, *, max_rows: int | None
    ) -> EngineResult:
        """Run one statement in a read-only transaction; the caller ends it."""
        self._run(conn, "BEGIN TRANSACTION READ ONLY", None)
        try:
            return self._run(conn, cypher, {**(params or {}), **self._SINGLE_STATEMENT}, max_rows=max_rows)
        except CypherError as exc:
            if "write query inside a read-only transaction" in exc.message:
                raise ReadOnlyViolation(
                    "This query is read-only; LadybugDB refused a write.",
                    hint="Use define_schema / upsert_nodes / upsert_edges for writes.",
                ) from exc
            raise

    def _end_read_only(self, conn: lb.Connection) -> bool:
        """Close a read-only transaction; False if the connection's state is unknown."""
        try:
            self._run(conn, "ROLLBACK", None)
        except CypherError as exc:
            # Some errors already ended the transaction in the engine.
            if exc.message != "No active transaction for ROLLBACK.":
                logger.warning("Discarding a read connection after a failed rollback: %s", exc.message)
                return False
        return True

    def _discard_reader(self, conn: lb.Connection) -> None:
        self._configured_timeouts.pop(conn, None)
        self._prepared_catalog.pop(conn, None)
        with suppress(Exception):
            conn.close()
        # Replace it: a caller may already be waiting on the pool's queue.
        replacement = None
        with suppress(Exception):
            replacement = lb.Connection(self._db)
            self._set_timeout(replacement, 0)
            if self.plan_cache_safe:
                self._configure_plan_cache(replacement)
        if replacement is not None:
            self._readers.put(replacement)
        else:
            with self._readers_lock:
                self._readers_created -= 1

    def iter_rows(self, cypher: str) -> Generator[dict[str, Any], None, None]:
        """Stream a trusted bulk-transfer query without a Python table-sized list.

        The caller owns snapshot/lifecycle admission and must exhaust or close
        this iterator on its creating thread. Ordinary bounded queries use execute.
        """
        owned = self.in_write_transaction
        conn = self._write_conn if owned else self._borrow_reader()
        result = None
        try:
            self._clear_prepared_cache(conn)
            charge("statements")
            self._set_timeout(conn)
            executed = conn.execute(cypher)
            if isinstance(executed, list):
                for item in executed:
                    item.close()
                raise CypherError("Bulk snapshot reads require exactly one statement")
            result = executed
            columns = list(result.get_column_names())
            while result.has_next():
                charge("result_rows")
                row = [_plain(v) for v in result.get_next()]
                charge_result(row)
                yield dict(zip(columns, row, strict=True))
        except GragError:
            raise
        except Exception as exc:
            if str(exc).strip() == "Interrupted.":
                raise QueryInterruptedError() from exc
            raise CypherError(str(exc), hint="Bulk snapshot read failed; no complete backup was produced.") from exc
        finally:
            try:
                if result is not None:
                    result.close()
            finally:
                if not owned:
                    self._readers.put(conn)

    def execute_write(
        self, cypher: str, params: dict[str, Any] | None = None
    ) -> EngineResult:
        """Run a write or DDL statement, serialized on the write connection.

        Ladybug keys its implicit prepared-statement cache on query text and
        parameter type signature. On 0.20.0/0.20.1, repeated writes with
        same-typed params reused stale first-execution state instead of
        re-scanning with the new parameters — silent corruption across the
        write path: a second upsert of the same node raised duplicate-PK
        instead of updating; a second ``define_schema`` failed the same way;
        every edge after the first of its type collapsed onto the first edge's
        endpoints; a parameterized DELETE (edge pruning) targeted the first
        row's endpoints. LadybugDB 0.22 fixed that; on 0.20.2+ the plan cache
        is disabled on every connection (kill switch), with per-statement
        eviction as the fallback on older runtimes. See
        tests/test_mutate.py::test_upsert_edges_distinct_endpoints_*.
        """
        with self._write_lock:
            if self._writer_recovery_required:
                raise TransactionOutcomeUnknown()
            self.schema_cache.clear()
            if cypher.lstrip().upper().startswith(("ALTER ", "CREATE NODE TABLE ", "CREATE REL TABLE ", "DROP TABLE ", "COMMIT", "ROLLBACK")):
                # The Python prepared statement can retain a bound RETURN n
                # shape after ALTER even with physical plan caching disabled.
                # Commit invalidation also covers readers used during the DDL
                # transaction; rollback must invalidate its temporary shape.
                self._catalog_generation += 1
            if self._transaction_failed:
                raise CypherError(
                    "The write transaction has failed; further statements are refused.",
                    hint="Exit the transaction and retry the complete operation.",
                )
            try:
                self._clear_prepared_cache(self._write_conn)
                return self._run(self._write_conn, cypher, params)
            except BaseException:
                if self._transaction_owner == threading.get_ident():
                    # Some engine errors abort the native transaction. Never
                    # let a caught error turn later statements into autocommits.
                    self._transaction_failed = True
                raise
            finally:
                # Ladybug creates the WAL lazily on the first write.
                self._secure_database_files()
                self._note_write()

    @contextmanager
    def serialized_writes(self) -> Iterator[None]:
        """Exclude competing writers across a short read/check/write sequence.

        Reentrant, including inside write_transaction. This is a lock, not
        a transaction: statements still autocommit unless one is active.
        Use execute_write for reads that need the writer's catalog.
        """
        with self._write_lock:
            yield

    @property
    def in_write_transaction(self) -> bool:
        return self._transaction_owner == threading.get_ident()

    @contextmanager
    def atomic_writes(self) -> Iterator[None]:
        """Join an enclosing ingest transaction or own this mutation's commit.

        Joining does not imply a savepoint. Even a caught Python validation
        failure poisons the outer transaction so partial writes cannot commit.
        """
        with self._write_lock:
            if self.in_write_transaction:
                try:
                    yield
                except BaseException:
                    self._transaction_failed = True
                    raise
            else:
                with self.write_transaction():
                    yield

    @contextmanager
    def write_transaction(self) -> Iterator[None]:
        """Commit one write operation atomically on the serialized writer.

        Reads on this thread share the writer and see their own changes;
        other threads keep reading committed state through the reader pool.
        DDL and registry writes can share the transaction. Do expensive input
        parsing before entering. Nested transactions are rejected rather than
        implying savepoint semantics.
        """
        with self._write_lock:
            if self._transaction_owner is not None:
                raise CypherError(
                    "Nested write transactions are not supported.",
                    hint="Use the existing transaction for the complete operation.",
                )
            self.execute_write("BEGIN TRANSACTION")
            self._transaction_owner = threading.get_ident()
            try:
                yield
                self.execute_write("COMMIT")
            except BaseException:
                # A native statement failure may already have rolled back;
                # preserve the original error if ROLLBACK says so. Bypass
                # execute_write's failed-transaction guard for cleanup only.
                try:
                    self._clear_prepared_cache(self._write_conn)
                    self._run(self._write_conn, "ROLLBACK", None)
                except BaseException as cleanup:
                    if not (isinstance(cleanup, CypherError) and cleanup.message == "No active transaction for ROLLBACK."):
                        self._writer_recovery_required = True
                        logger.exception("Transaction rollback failed; writer requires reopening")
                        raise TransactionOutcomeUnknown() from cleanup
                raise
            finally:
                self._transaction_owner = None
                self._transaction_failed = False
                self._catalog_generation += 1
                self._secure_database_files()

    # Ladybug's Python layer memoises PreparedStatement objects per (query
    # text, param types) without bound. With a safe plan cache that memo is
    # harmless for correctness but grows with every distinct user Cypher
    # text on a long-running server, so it is trimmed past this size.
    _PREPARED_MEMO_LIMIT = 256
    # LadybugDB 0.22.0 fixed the cached-plan replays the kill switch guarded
    # against (LadybugDB#1158, #1161, #1169, #1259); grag's full suite and a
    # repeated parameterized QUERY_FTS_INDEX pass with its plan cache on.
    _TRUSTED_PLAN_CACHE = (0, 22, 0)

    @classmethod
    def _plan_cache_trusted(cls) -> bool:
        return _version_tuple(importlib.metadata.version("ladybug")) >= cls._TRUSTED_PLAN_CACHE

    def _configure_plan_cache(self, conn: lb.Connection) -> bool:
        """Make LadybugDB's cached-physical-plan fast path safe on `conn`.

        From 0.22.0 the cache is left on. Before that,
        ``enable_cached_prepared_statement`` (0.20.2+) is the upstream kill
        switch for the class of bugs behind LadybugDB/ladybug#841/#870/#877:
        a re-executed parameterized statement replaying its first execution's
        state. With it set to ``'none'`` every execution maps a fresh plan.
        Either way only the Python memo's catalog re-bind and trim remain.
        Returns False on runtimes that do not know the setting (the fallback
        path evicts every prepared statement instead).
        """
        if self._plan_cache_trusted():
            return True
        try:
            self._run(conn, "CALL enable_cached_prepared_statement='none'", None)
        except CypherError:
            return False
        return True

    def _clear_prepared_write_cache(self) -> None:
        """Drop every cached prepared statement on the write connection."""
        self._clear_prepared_cache(self._write_conn)

    def _clear_prepared_cache(self, conn: lb.Connection) -> None:
        """Keep a connection's prepared-statement memo from replaying stale plans.

        With a safe plan cache (trusted from 0.22.0, switched off on 0.20.2+),
        cached entries are safe to reuse — only their unbounded growth is a concern,
        so the memo is trimmed best-effort once it passes _PREPARED_MEMO_LIMIT.

        Fallback (older runtimes): drop every cached prepared statement before
        each execution. This reaches into ladybug's private cache; a runtime
        without those internals cannot apply the workaround, so the query is
        refused rather than risking silent corruption. Clearing only the
        caller's query text is insufficient: Ladybug rewrites some
        parameterized statements before caching them (notably ``to_json`` and
        BLOB parameters), so the cache key can differ from the input Cypher.
        """
        cache = getattr(conn, "_pybind_implicit_prepared_cache", None)
        lock = getattr(conn, "_prepared_cache_lock", None)
        catalog_current = self._prepared_catalog.get(conn) == self._catalog_generation
        if self.plan_cache_safe and catalog_current:
            if cache is not None and lock is not None:
                with suppress(Exception):
                    if len(cache) > self._PREPARED_MEMO_LIMIT:
                        self._evict_prepared(cache, lock)
            return
        if cache is None or lock is None:
            raise ConfigurationError(
                "LadybugDB query safety check failed: the runtime does not "
                "expose the prepared-statement cache internals grag requires; "
                "refusing the query to prevent cached-plan data corruption.",
                hint="Install the verified runtime with: pip install 'ladybug==0.22.3'.",
            )
        self._evict_prepared(cache, lock)
        self._prepared_catalog[conn] = self._catalog_generation

    @staticmethod
    def _evict_prepared(cache: dict, lock: Any) -> None:
        with lock:
            prepared_statements = list(cache.values())
            cache.clear()
        # Do not invoke driver cleanup while holding its private cache lock;
        # a future close() implementation may acquire connection state itself.
        for prepared in prepared_statements:
            close = getattr(prepared, "close", None)
            if close is not None:
                with suppress(Exception):
                    close()

    def _secure_database_files(self) -> None:
        """Keep the database and its transient WAL private to the owner."""

        if self._db_path is None or os.name == "nt":
            return
        for path in (self._db_path, Path(f"{self._db_path}.wal")):
            with suppress(FileNotFoundError):
                path.chmod(0o600)

    def _run(
        self, conn: lb.Connection, cypher: str, params: dict[str, Any] | None, *, max_rows: int | None = None
    ) -> EngineResult:
        command = cypher.strip().rstrip(";").strip().upper()
        completion = command in {"COMMIT", "ROLLBACK", "CHECKPOINT"}
        # Cleanup must still run after an operation exhausts its work budget.
        if not completion:
            charge("statements")
        commit_started = False
        try:
            # Never report an interrupted completion as a rolled-back write.
            # Leave its zero timeout in place until the NEXT statement, avoiding
            # a setter failure after COMMIT being mistaken for a failed commit.
            self._set_timeout(conn, 0 if completion else None)
            commit_started = command == "COMMIT" and conn is self._write_conn
            results = conn.execute(cypher, prepare_parameters(conn, params))
            # The bindings return a list of QueryResults for multi-statement
            # strings; grag only ever sends one statement at a time.
            result = results[-1] if isinstance(results, list) else results
            columns = list(result.get_column_names())
            rows: list[list[Any]] = []
            try:
                while (max_rows is None or len(rows) < max_rows) and result.has_next():
                    charge("result_rows")
                    row = [_plain(v) for v in result.get_next()]
                    charge_result(row)
                    rows.append(row)
            finally:
                result.close()
            return EngineResult(columns, rows)
        except BaseException as exc:
            if commit_started:
                self._writer_recovery_required = True
                logger.exception("COMMIT result uncertain; writer requires reopening")
                raise TransactionOutcomeUnknown() from exc
            if isinstance(exc, GragError) or not isinstance(exc, Exception):
                raise
            if str(exc).strip() == "Interrupted.":
                raise QueryInterruptedError() from exc
            if str(exc).startswith("Runtime exception: FTS index '") and "is inconsistent:" in str(exc):
                from grag.core.errors import IndexConsistencyError

                raise IndexConsistencyError(str(exc)) from exc
            if "stale string primary-key hash index entry" in str(exc):
                from grag.core.errors import StaleIndexError

                raise StaleIndexError(str(exc)) from exc
            if str(exc).startswith("Buffer manager exception:") and "buffer pool is full" in str(exc):
                from grag.core.errors import ResourceLimitError

                raise ResourceLimitError("native_buffer_bytes", self.config.buffer_pool_size,
                    hint="Narrow the query/labels/hops or restart with more GRAG_BUFFER_POOL_MB if the machine has capacity. The default is 256 MiB; this is a memory limit, not a Cypher syntax error.") from exc
            if "but its extension is not loaded" in str(exc):
                raise CypherError(
                    str(exc),
                    hint="This table's index needs a LadybugDB extension that is not cached. Run grag doctor "
                    "--prepare while online, then restart grag. Keep the database and sidecars.",
                ) from exc
            raise CypherError(
                str(exc),
                hint="Check Cypher syntax and confirm table/property names via describe_schema.",
            ) from exc

    # -- extensions --------------------------------------------------------------

    def load_extension(self, name: str) -> None:
        """Use a cached extension first; preserve first-use installation errors."""
        validate_identifier(name)
        try:
            self.execute_write(f"LOAD EXTENSION {name}")
            return
        except CypherError:
            pass
        logger.warning("Preparing %s extension: first use may download from extension.ladybugdb.com to ~/.lbdb/extension.", name)
        try:
            self.execute_write(f"INSTALL {name}")
            self.execute_write(f"LOAD EXTENSION {name}")
        except CypherError as exc:
            raise GragError(
                f"Extension '{name}' is unavailable: {exc.message}",
                hint="First INSTALL requires network access to extension.ladybugdb.com and "
                "a writable ~/.lbdb/extension cache. Run grag doctor --prepare while online, "
                "then grag doctor to verify cached assets. Keep the database and sidecars.",
            ) from exc

    # -- internals -----------------------------------------------------------------

    def _borrow_reader(self) -> lb.Connection:
        try:
            return self._readers.get_nowait()
        except queue.Empty:
            with self._readers_lock:
                if self._readers_created < self.config.max_read_conns:
                    conn = lb.Connection(self._db)
                    try:
                        self._set_timeout(conn, 0)
                        if self.plan_cache_safe:
                            self._configure_plan_cache(conn)
                    except BaseException:
                        self._configured_timeouts.pop(conn, None)
                        conn.close()
                        raise
                    self._readers_created += 1
                    return conn
            return self._readers.get()  # all busy: wait for one to come back

    def _set_timeout(self, conn: lb.Connection, milliseconds: int | None = None) -> None:
        milliseconds = self._statement_timeout_ms if milliseconds is None else milliseconds
        if self._configured_timeouts.get(conn) != milliseconds:
            configure_query_timeout(conn, milliseconds)
            self._configured_timeouts[conn] = milliseconds

    def runtime_info(self) -> dict[str, Any]:
        from importlib.metadata import version

        return {"backend": connection_backend(self._write_conn), "version": version("ladybug"),
                "statement_timeout_ms": self._statement_timeout_ms,
                "timeout_mode": "native", "completion_timeout_ms": 0,
                "plan_cache": ("on" if self._plan_cache_trusted() else "off") if self.plan_cache_safe else "evict",
                "writer_state": "reopen_required" if self._writer_recovery_required else "ready"}

    # Continuous writes never go quiet; checkpoint at least this often anyway.
    _CHECKPOINT_MAX_DELAY_S = 30.0

    def _note_write(self) -> None:
        """Record write activity and make sure a checkpoint will follow it."""
        if not self._checkpoint_idle_s:
            return
        now = time.monotonic()
        with self._checkpoint_cv:
            self._last_write = now
            if self._wal_dirty_since is None:
                self._wal_dirty_since = now
            if self._checkpointer is None and not self._closing:
                self._checkpointer = threading.Thread(
                    target=self._checkpoint_loop, name="grag-checkpoint", daemon=True
                )
                self._checkpointer.start()

    def _checkpoint_loop(self) -> None:
        """Checkpoint the WAL once writes go quiet, then exit.

        A crash replays only the WAL written since the last checkpoint, and
        LadybugDB 0.20.x cannot replay its own embedding records at all, so a
        long-lived server must not leave weeks of writes in the WAL. The thread
        exists only while writes are pending: an engine that is never written,
        or never closed, does not keep one alive.
        """
        idle = self._checkpoint_idle_s
        max_delay = max(idle, self._CHECKPOINT_MAX_DELAY_S)
        retry_at = 0.0
        failures = 0
        while True:
            with self._checkpoint_cv:
                while True:
                    if self._closing or self._wal_dirty_since is None:
                        self._checkpointer = None
                        return
                    due = max(retry_at, min(self._last_write + idle, self._wal_dirty_since + max_delay))
                    wait = due - time.monotonic()
                    if wait <= 0:
                        break
                    self._checkpoint_cv.wait(wait)
            # Writers hold the lock per statement or per transaction; recheck
            # for close at least once a second while waiting for it.
            if not self._write_lock.acquire(timeout=1.0):
                continue
            try:
                if self._writer_recovery_required:
                    with self._checkpoint_cv:
                        self._checkpointer = None
                    return
                if self._closing:
                    continue
                # Reads routed through the writer mark activity too; an empty
                # WAL has nothing to flush, so don't hold writers for it. After
                # a failure, retry regardless of what the file looks like.
                wal = Path(f"{self._db_path}.wal")
                if failures or (wal.exists() and wal.stat().st_size > 0):
                    self._run(self._write_conn, "CHECKPOINT", None)
                failures = 0
                with self._checkpoint_cv:
                    self._wal_dirty_since = None
            except Exception:
                failures += 1
                retry_at = time.monotonic() + min(60.0, idle * 2.0**failures)
                logger.warning("WAL checkpoint failed (attempt %d); will retry", failures, exc_info=True)
            finally:
                self._write_lock.release()

    def close(self) -> None:
        with self._checkpoint_cv:
            self._closing = True
            checkpointer = self._checkpointer
            self._checkpoint_cv.notify_all()
        if checkpointer is not None and checkpointer is not threading.current_thread():
            checkpointer.join()
        self.code_parse_cache.clear()
        # Flush the WAL to the main database file so that if the process is
        # restarted immediately there is no WAL to replay (and no replay failure
        # risk). Suppress failures: the write connection may already be closed or
        # the DB may be read-only.
        if not self.read_only and not self._writer_recovery_required:
            with suppress(Exception):
                self._run(self._write_conn, "CHECKPOINT", None)
        conns = [self._write_conn]
        while True:
            try:
                conns.append(self._readers.get_nowait())
            except queue.Empty:
                break
        for conn in conns:
            close = getattr(conn, "close", None)
            if callable(close):
                with suppress(Exception):  # close() must never raise
                    close()
        self._configured_timeouts.clear()
        # The Database holds the buffer manager's (very large) virtual mapping;
        # without closing it, processes that open many engines leak address space.
        db_close = getattr(self._db, "close", None)
        if callable(db_close):
            with suppress(Exception):  # close() must never raise
                db_close()

    def __enter__(self) -> Engine:  # noqa: PYI034 — Self needs typing_extensions on py3.10
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _version_tuple(version: str) -> tuple[int, ...]:
    """Lenient "0.3.7" -> (0, 3, 7); unparseable parts end the tuple."""
    parts: list[int] = []
    for piece in version.split("."):
        digits = ""
        for ch in piece:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


# --- value normalization -----------------------------------------------------------


def _plain(v: Any) -> Any:
    """Convert ladybug values to plain python (recursing into dicts/lists)."""
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def is_internal_label(name: Any) -> bool:
    """grag-internal tables (e.g. the _grag_tables registry) use the reserved
    "_" prefix; they are never part of the user-facing data model."""
    return isinstance(name, str) and name.startswith(RESERVED_PREFIX)


def is_node_value(v: Any) -> bool:
    return isinstance(v, dict) and "_ID" in v and "_LABEL" in v and "_SRC" not in v


def is_rel_value(v: Any) -> bool:
    return isinstance(v, dict) and "_SRC" in v and "_DST" in v


def is_path_value(v: Any) -> bool:
    return isinstance(v, dict) and "_NODES" in v and "_RELS" in v


def _internal_key(id_dict: Any) -> tuple:
    if isinstance(id_dict, dict):
        return (id_dict.get("table"), id_dict.get("offset"))
    return (None, None)


def node_record_from_value(
    v: dict, pk_by_label: dict[str, str] | None = None
) -> NodeRecord:
    label = str(v.get("_LABEL", ""))
    pk = (pk_by_label or {}).get(label)
    if pk and pk in v:
        nid = make_node_id(label, v[pk])
    else:
        table, offset = _internal_key(v.get("_ID"))
        nid = f"{label}#{table}:{offset}"
    # None values appear when a MATCH spans labels (LadybugDB returns the union
    # schema); omit them — null props are noise for LLM/UI consumers.
    props = {
        k: val
        for k, val in v.items()
        if k not in _HIDDEN_NODE_PROPS and val is not None
    }
    return NodeRecord(id=nid, label=label, properties=props)


def edge_record_from_value(v: dict, id_of_internal: dict[tuple, str]) -> EdgeRecord:
    rtype = str(v.get("_LABEL") or v.get("_TYPE") or "REL")
    src = id_of_internal.get(_internal_key(v.get("_SRC")), _fallback_ref(v.get("_SRC")))
    dst = id_of_internal.get(_internal_key(v.get("_DST")), _fallback_ref(v.get("_DST")))
    props = {
        k: val for k, val in v.items() if k not in _HIDDEN_REL_PROPS and val is not None
    }
    return EdgeRecord(
        id=f"{rtype}:{src}->{dst}", type=rtype, source=src, target=dst, properties=props
    )


def _fallback_ref(ref: Any) -> str:
    table, offset = _internal_key(ref)
    return f"#{table}:{offset}"


def _has_internal_graph_value(cell: Any) -> bool:
    """True if a result cell holds (or nests) a node/rel from an internal table."""
    if is_node_value(cell) or is_rel_value(cell):
        label = cell.get("_LABEL") or cell.get("_TYPE")
        return is_internal_label(label)
    if is_path_value(cell):
        return any(
            _has_internal_graph_value(x)
            for x in (*cell.get("_NODES", []), *cell.get("_RELS", []))
        )
    if isinstance(cell, (list, tuple)):
        return any(_has_internal_graph_value(x) for x in cell)
    if isinstance(cell, dict):
        return any(_has_internal_graph_value(x) for x in cell.values())
    return False


def drop_internal_rows(result: EngineResult) -> EngineResult:
    """Remove rows that surface nodes/rels from internal tables (_-prefixed).

    Applied to user-facing read paths (cypher_query): a bare MATCH (n) spans
    every node table including the _grag_tables registry, and those rows are
    noise for callers. Introspection code queries the catalog via
    engine.execute directly, so it is unaffected.
    """
    rows = [
        row
        for row in result.rows
        if not any(_has_internal_graph_value(cell) for cell in row)
    ]
    return EngineResult(result.columns, rows)


def extract_subgraph(
    result: EngineResult, pk_by_label: dict[str, str] | Callable[[], dict[str, str] | None] | None = None
) -> Subgraph:
    """Collect every node/rel (including inside paths/lists) in a result set.

    Two passes: nodes first so rel endpoints resolve to canonical node ids.
    Rels whose endpoints were not returned in the same result get internal-id
    references — always RETURN endpoints alongside rels in grag's own queries.
    """
    node_vals: list[dict] = []
    rel_vals: list[dict] = []

    def walk(v: Any) -> None:
        if is_node_value(v):
            node_vals.append(v)
        elif is_rel_value(v):
            rel_vals.append(v)
        elif is_path_value(v):
            for n in v.get("_NODES", []):
                walk(n)
            for r in v.get("_RELS", []):
                walk(r)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)

    for row in result.rows:
        for cell in row:
            walk(cell)

    if callable(pk_by_label):
        # Scalar/projection/empty results need no catalog work. Resolve only
        # when canonical node identities are actually part of the response.
        pk_by_label = pk_by_label() if node_vals else None

    nodes: dict[str, NodeRecord] = {}
    id_of_internal: dict[tuple, str] = {}
    for v in node_vals:
        rec = node_record_from_value(v, pk_by_label)
        nodes.setdefault(rec.id, rec)
        id_of_internal[_internal_key(v.get("_ID"))] = rec.id

    edges: dict[str, EdgeRecord] = {}
    for v in rel_vals:
        erec = edge_record_from_value(v, id_of_internal)
        edges.setdefault(erec.id, erec)

    return Subgraph(nodes=list(nodes.values()), edges=list(edges.values()))
