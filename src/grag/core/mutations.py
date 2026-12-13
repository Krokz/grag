"""Validate and commit a complete upsert, with optional durable retry receipts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.errors import ConflictError, NotFoundError, SchemaError
from grag.core.ident import validate_identifier
from grag.core.limits import (
    MAX_RECEIPT_BYTES,
    MAX_RECEIPTS,
    MAX_RESPONSE_BYTES,
    check_size,
    json_bytes,
)
from grag.core.mutate import (
    _coerce_value,
    _node_pks,
    _rel_endpoints,
    _sanitize_props,
    _table_columns,
    _table_index,
    _upsert_edges,
    _upsert_nodes,
)
from grag.core.revisions import (
    RELATIONSHIP_REVISION_PREFIX,
    canonical_json,
    content_revision,
)
from grag.core.types import (
    RESERVED_PREFIX,
    MutationSummary,
    UpsertEdge,
    UpsertEdgesRequest,
    UpsertNode,
    UpsertNodesRequest,
    make_node_id,
)

OPERATIONS_TABLE = "_grag_operations"


@dataclass
class Target:
    query: str
    params: dict[str, Any]
    identity: str
    expected: str | None

    def revision(self, engine: Engine) -> str:
        rows = engine.execute(self.query, self.params).rows
        if len(rows) > 1:
            raise SchemaError(
                f"Multiple relationships have identity {self.identity}; reconcile duplicates before upserting"
            )
        return content_revision(rows[0][0]) if rows else "absent"


def _key(label: str, value: Any, pks: dict, columns: dict) -> Any:
    pk = pks.get(label)
    if pk is None:
        raise SchemaError(
            f"Unknown node label or missing primary key: {label}",
            hint="Call define_schema for this node label first; inspect describe_schema.",
        )
    validate_identifier(label)
    validate_identifier(pk)
    ok, coerced = _coerce_value(columns[pk], value)
    if value is None or not ok or isinstance(coerced, (list, dict, tuple, set)):
        raise SchemaError(
            f"Invalid primary key for {label}.{pk}: expected non-null {columns[pk]}",
            hint="Pass the scalar key value in 'key' (for example \"my-record\"), "
            "not an object, list or null; keep other fields in 'properties'.",
        )
    return coerced


def _prepare(
    engine: Engine, req: UpsertNodesRequest | UpsertEdgesRequest
) -> tuple[list[UpsertNode], list[UpsertEdge], list[Target], list[str]]:
    pks = _node_pks(engine)
    rels = _rel_endpoints(engine)
    cache: dict[str, dict] = {}

    def columns(label: str) -> dict:
        validate_identifier(label)
        if label not in cache:
            cache[label] = _table_columns(engine, label)
        return cache[label]

    def node_key(label: str, key: Any) -> Any:
        if label not in pks:
            raise SchemaError(
                f"Unknown node label '{label}'",
                hint="Call define_schema first; inspect describe_schema for existing labels.",
            )
        return _key(label, key, pks, columns(label))

    warnings: list[str] = []
    targets: list[Target] = []
    nodes: list[UpsertNode] = []
    pending: list[tuple[str, Any]] = []
    for node in req.nodes if isinstance(req, UpsertNodesRequest) else []:
        key = node_key(node.label, node.key)
        pk = pks[node.label]
        if pk in node.properties:
            raise SchemaError(
                f"Primary key {node.label}.{pk} belongs in key, not properties",
                hint="Remove the primary-key property and retry the complete batch.",
            )
        _, _, accepted = _sanitize_props(
            props=node.properties,
            columns=columns(node.label),
            alias="n",
            owner=f"Node {node.label}:{key}",
            warnings=warnings,
        )
        nodes.append(node.model_copy(update={"key": key, "properties": accepted}))
        pending.append((node.label, key))
        targets.append(
            Target(
                f"MATCH (n:{node.label} {{{pk}: $key}}) RETURN n",
                {"key": key},
                make_node_id(node.label, key),
                node.expected_revision,
            )
        )

    edges: list[UpsertEdge] = []
    checked: list[tuple[str, Any]] = []
    for edge in req.edges:
        if edge.expected_revision not in (None, "absent") and not edge.expected_revision.startswith(RELATIONSHIP_REVISION_PREFIX):
            raise ConflictError(
                "Legacy relationship revision; nothing from this operation was saved",
                code="revision_conflict",
                hint="Read the relationship again for its portable r2: revision, then reconcile the edit and use a new operation_id. Exact retries of already committed operations still replay their original receipt.",
            )
        if edge.type not in rels:
            raise SchemaError(
                f"Unknown rel type '{edge.type}'",
                hint=f"Use an existing relationship type ({sorted(rels) or 'none defined'}) or call "
                "define_schema first. When schema changes are not permitted, omit the edge and "
                "state the relationship in the node body.",
            )
        if (edge.from_label, edge.to_label) != rels[edge.type]:
            raise SchemaError(
                f"Rel '{edge.type}' connects {rels[edge.type]}, not ({edge.from_label}, {edge.to_label})",
                hint=f"Use from_label='{rels[edge.type][0]}' and to_label='{rels[edge.type][1]}', or define a separate relationship.",
            )
        fk, tk = (
            node_key(edge.from_label, edge.from_key),
            node_key(edge.to_label, edge.to_key),
        )
        for label, key in ((edge.from_label, fk), (edge.to_label, tk)):
            if (label, key) in pending or (label, key) in checked:
                continue
            checked.append((label, key))
            if not engine.execute(
                f"MATCH (n:{label} {{{pks[label]}: $key}}) RETURN n.{pks[label]} LIMIT 1",
                {"key": key},
            ).rows:
                raise NotFoundError(
                    f"Edge endpoint node does not exist: {label}:{key}",
                    hint="Include the node in this upsert_nodes batch, or call upsert_nodes first.",
                )
        _, _, accepted = _sanitize_props(
            props=edge.properties,
            columns=columns(edge.type),
            alias="r",
            owner=f"Edge {edge.type}({edge.from_label}:{fk}->{edge.to_label}:{tk})",
            warnings=warnings,
        )
        edges.append(
            edge.model_copy(
                update={"from_key": fk, "to_key": tk, "properties": accepted}
            )
        )
        targets.append(
            Target(
                f"MATCH (a:{edge.from_label} {{{pks[edge.from_label]}: $fk}})-[r:{edge.type}]->(b:{edge.to_label} {{{pks[edge.to_label]}: $tk}}) RETURN r",
                {"fk": fk, "tk": tk},
                f"{edge.type}:{make_node_id(edge.from_label, fk)}->{make_node_id(edge.to_label, tk)}",
                edge.expected_revision,
            )
        )
    # Every guard checks the state before this request's first write, including
    # repeated identities. Duplicate unguarded patches retain their input order.
    for target in targets:
        if target.expected is not None and target.revision(engine) != target.expected:
            raise ConflictError(
                f"Revision conflict for {target.identity}; nothing from this operation was saved",
                code="revision_conflict",
                hint="Read the current entity, reconcile the edit, and retry with its _revision and a new operation_id. Use expected_revision='absent' for create-only writes.",
            )
    return nodes, edges, targets, warnings


# A receipt's digest is prefixed with the request encodings its writer kept
# distinct: "g" for observed guards, "c" for create-only provenance. A digest
# without a flag was written by an earlier grag (or by a lineage that lacked
# that field); only then is it checked against that flag's legacy encoding.
RECEIPT_FLAGS = "cg"


def split_receipt_digest(stored: str) -> tuple[str, str]:
    """Return (flags, digest) for a stored receipt digest."""
    flags, _, digest = stored.rpartition(":")
    return flags, digest
RECONCILE_HINT = (
    "Retry an ambiguous result with exactly the original request and operation_id. "
    "If the original cannot be reproduced (for example, another grag version sent it), "
    "check whether that write landed with 'grag inspect <id> --history' "
    "(get_context with history=true), then use a new operation_id for any further change."
)


def _operation_conflict(operation_id: str, detail: str | None = None) -> ConflictError:
    message = f"operation_id {operation_id!r} was already used with a different request"
    return ConflictError(
        f"{message}; {detail}" if detail else message,
        code="operation_id_conflict",
        hint=RECONCILE_HINT,
    )


def _history_before(engine: Engine, identity: str, revision: str) -> list[dict[str, Any]]:
    """History metadata recorded immediately before each entry whose result is `revision`."""
    from grag.core.evidence import HISTORY_TABLE

    if HISTORY_TABLE not in _table_index(engine):
        return []
    rows = engine.execute(
        f"MATCH (h:{HISTORY_TABLE}) WHERE h.node_id = $node RETURN h.sequence, h.metadata",
        {"node": identity},
    ).rows
    by_seq = {int(seq): json.loads(meta) for seq, meta in rows}
    return [by_seq[seq - 1] for seq in sorted(by_seq)
            if seq >= 1 and seq - 1 in by_seq and by_seq[seq].get("revision") == revision]


def _source_forms(
    node: UpsertNode, disposition: str | None, prior_sources: list[str | None]
) -> list[tuple[UpsertNode, str | None, str]]:
    """Earlier encodings of create-only provenance, with why each is (not) equivalent.

    Clients before create_source resolved the default themselves. main and
    PR 20 always sent the CLI default as an explicit source; PR 19 sent it only
    when its pre-check found no record and omitted it otherwise. Each form
    writes the same values as this request only under one stored outcome:
    the explicit form when the write created the node, or when tracked history
    shows the node already had that source; the omitted form when the node
    already existed. Returns (node, refusal or None, description).
    """
    if node.create_source is None or node.source is not None:
        return []
    unknown = "the receipt does not record whether the write created the node"
    explicit_ok = disposition == "created" or (
        disposition in ("recorded", "not_recorded") and bool(prior_sources)
        and all(source == node.create_source for source in prior_sources))
    omitted = node.model_copy(update={"create_source": None})
    explicit = node.model_copy(update={"source": node.create_source, "create_source": None})
    return [
        (explicit,
         None if explicit_ok else unknown if disposition is None else (
             f"an earlier grag set source {node.create_source!r} on an existing node whose previous "
             "source is not recorded in history; this request would leave that source unchanged"),
         "client-resolved create provenance"),
        (omitted,
         None if disposition in ("recorded", "not_recorded") else unknown if disposition is None else (
             f"an earlier grag created the node without a source; this request would have "
             f"recorded {node.create_source!r}"),
         "provenance omitted for an existing node"),
    ]


def _legacy_equivalent(
    engine: Engine, req: UpsertNodesRequest | UpsertEdgesRequest, stored: str, summary: MutationSummary,
    flags: str = "",
) -> str | None:
    """Name the earlier encoding of this same write, when durable evidence proves it.

    Only receipts of single-node requests qualify, and each legacy encoding
    only when the receipt's writer did not flag it ("g" keeps explicit and
    observed guards apart, "c" explicit and create-only sources). A
    candidate needs an exact digest match, never the operation ID alone, and
    a stored outcome under which both encodings write the same values. Two
    earlier encodings are recognised, alone or together: PR 20 sent a tracked
    overwrite's observed revision as expected_revision (recovered from the
    history entry that produced the receipt's revision, or "absent" when the
    receipt says the write created the node), and clients before
    create_source resolved the default source themselves. A digest match
    whose outcome differs is refused with the reason. Nothing is read from
    current state and the stored receipt is never rewritten.
    """
    if not isinstance(req, UpsertNodesRequest) or len(req.nodes) != 1:
        return None
    node = req.nodes[0]
    identities = list(summary.history) or list(summary.revisions)
    if len(identities) != 1:
        return None
    identity = identities[0]
    disposition = summary.history.get(identity)
    revision = summary.revisions.get(identity)
    prior = _history_before(engine, identity, revision) if revision else []
    forms: list[tuple[UpsertNode, str | None, str]] = [(node, None, "")]
    if "c" not in flags:
        forms += _source_forms(node, disposition, [entry.get("source") for entry in prior])
    guards: list[tuple[str | None, str]] = [(None, "")]
    if node.observed_revision is not None and "g" not in flags:
        values = list(dict.fromkeys(entry["revision"] for entry in prior if entry.get("revision")))
        if disposition == "created":
            values.append("absent")
        guards += [(value, "observed revision sent as expected_revision") for value in values]
    for candidate, refusal, source_note in forms:
        for value, guard_note in guards:
            encoded = candidate if value is None else candidate.model_copy(
                update={"expected_revision": value, "observed_revision": None})
            if encoded is node:
                continue  # the current encoding was already compared
            if request_digest(req.model_copy(update={"nodes": [encoded]})) != stored:
                continue
            if refusal is not None:
                landed = f" That write is committed (revision {revision})." if revision else ""
                raise _operation_conflict(req.operation_id or "", refusal + "." + landed)
            return "; ".join(note for note in (source_note, guard_note) if note)
    return None


def _receipt(
    engine: Engine,
    operation_id: str,
    digest: str,
    req: UpsertNodesRequest | UpsertEdgesRequest | None = None,
) -> MutationSummary | None:
    if OPERATIONS_TABLE not in _table_index(engine):
        return None
    rows = engine.execute(
        f"MATCH (o:{OPERATIONS_TABLE} {{id: $id}}) RETURN o.digest, o.result",
        {"id": operation_id},
    ).rows
    if not rows:
        return None
    flags, stored = split_receipt_digest(rows[0][0])
    summary = MutationSummary.model_validate_json(rows[0][1])
    if stored == digest:
        return summary.model_copy(update={"replayed": True})
    legacy = _legacy_equivalent(engine, req, stored, summary, flags) if req is not None else None
    if legacy is None:
        raise _operation_conflict(operation_id)
    return summary.model_copy(update={
        "replayed": True,
        "warnings": [*summary.warnings,
                     f"Replayed a receipt written by an earlier grag ({legacy}); the stored receipt is unchanged."],
    })


def _resolve_create_source(engine: Engine, nodes: list[UpsertNode]) -> list[UpsertNode]:
    """Apply create-only provenance now that this attempt holds the write lock."""
    pks = _node_pks(engine)
    resolved = []
    for node in nodes:
        if node.create_source is None:
            resolved.append(node)
            continue
        source = node.source
        pk = pks.get(node.label)
        exists = bool(pk) and bool(engine.execute(
            f"MATCH (n:{validate_identifier(node.label)}) WHERE n.{pk} = $key RETURN count(n)",
            {"key": node.key},
        ).rows[0][0])
        if source is None and not exists:
            source = node.create_source
        resolved.append(node.model_copy(update={"source": source, "create_source": None}))
    return resolved


def request_digest(req: UpsertNodesRequest | UpsertEdgesRequest) -> str:
    """Retry identity for a mutation request: everything the caller intends.

    Requests without an observed guard or create_source hash exactly as
    before, so persisted receipts keep replaying. An observed guard
    contributes only its presence.
    """
    try:
        payload = req.model_dump(mode="json", exclude={"operation_id", "anchor_roots"})
        if isinstance(req, UpsertNodesRequest):
            for node, item in zip(req.nodes, payload["nodes"], strict=True):
                if node.evidence is None:
                    item.pop("evidence")  # preserve pre-M19 receipt digests
                else:
                    item["evidence"] = node.evidence.model_dump(mode="json", exclude_unset=True)
                if item.get("create_source") is None:
                    item.pop("create_source", None)  # preserve existing receipt digests
                if item.pop("observed_revision", None) is not None:
                    item["observed_guard"] = True
        encoded = canonical_json(
            {
                "contract": "grag-upsert-v1",
                "kind": type(req).__name__,
                "request": payload,
            }
        )
    except (ValueError, TypeError) as exc:
        raise SchemaError(
            f"Retryable mutation must contain finite JSON values: {exc}"
        ) from exc
    return hashlib.sha256(encoded.encode()).hexdigest()


def apply_mutation(
    engine: Engine, config: GragConfig, req: UpsertNodesRequest | UpsertEdgesRequest
) -> MutationSummary:
    # Retrying callers may reuse their model instance. Keep hashing, validation,
    # and publication bound to the same snapshot of its mutable input fields.
    req = req.model_copy(deep=True)
    with engine.serialized_writes():
        if req.operation_id and engine.in_write_transaction:
            with engine.atomic_writes():
                raise SchemaError(
                    "operation_id requires a top-level upsert; an enclosing transaction has not committed yet"
                )
        digest = None
        if req.operation_id:
            digest = request_digest(req)
            previous = _receipt(engine, req.operation_id, digest, req)
            if previous is not None:
                return previous
        if isinstance(req, UpsertNodesRequest) and any(
            node.observed_revision is not None for node in req.nodes
        ):
            # Enforce the observed guard on this attempt only; identity above
            # already excluded its value.
            req = req.model_copy(update={"nodes": [
                node.model_copy(update={
                    "expected_revision": node.observed_revision,
                    "observed_revision": None,
                }) if node.observed_revision is not None else node
                for node in req.nodes
            ]})
        if isinstance(req, UpsertNodesRequest) and any(node.create_source is not None for node in req.nodes):
            req = req.model_copy(update={"nodes": _resolve_create_source(engine, req.nodes)})

        # Validate before creating even the optional receipt table. When joined
        # to an ingest, Python validation errors must poison that transaction.
        with engine.atomic_writes():
            nodes, edges, targets, warnings = _prepare(engine, req)
            roots = req.anchor_roots if isinstance(req, UpsertNodesRequest) else []
            from grag.core.evidence import after_update, before_update, finish_update

            pks = {k: v for k, v in _node_pks(engine).items() if v is not None} if nodes else {}
            tracked_tables = {label for label in {node.label for node in nodes}
                              if "_evidence_seq" in _table_columns(engine, label)}
            prepared = [before_update(engine, node, pks[node.label])
                        if node.evidence is not None or node.label in tracked_tables else None
                        for node in nodes]
            # History disposition needs pre-write existence for nodes whose
            # history is not engaged (prepared is None); one batched lookup
            # per label, before any write.
            untracked_exists: set[tuple[str, Any]] = set()
            by_label: dict[str, list[Any]] = {}
            for node, prior in zip(nodes, prepared, strict=True):
                if prior is None:
                    by_label.setdefault(node.label, []).append(node.key)
            for label, keys in by_label.items():
                rows = engine.execute(
                    f"MATCH (n:{label}) WHERE n.{pks[label]} IN $keys RETURN n.{pks[label]}",
                    {"keys": keys},
                ).rows
                untracked_exists.update((label, row[0]) for row in rows)
            if any(item is not None for item in prepared):
                identities = [(node.label, str(node.key)) for node in nodes]
                if len(set(identities)) != len(identities):
                    raise SchemaError("History-tracked batches require one patch per node identity")
            if req.operation_id and OPERATIONS_TABLE not in _table_index(engine):
                engine.execute_write(
                    f"CREATE NODE TABLE {OPERATIONS_TABLE}(id STRING PRIMARY KEY, digest STRING, result STRING)"
                )
            node_summary = (
                _upsert_nodes(engine, config, UpsertNodesRequest(nodes=nodes))
                if nodes
                else MutationSummary()
            )
            for node, prior in zip(nodes, prepared, strict=True):
                after_update(engine, node, pks[node.label], prior, anchor_roots=roots)
            chain_steps: list[str] = []
            for node, prior in zip(nodes, prepared, strict=True):
                finish_update(engine, node, pks[node.label], prior, chain_steps=chain_steps)
            # Advisory only: when the prior body is retained in history and the
            # new value still embeds it verbatim, flag the duplication. Content
            # is never altered or removed — quotation can be intentional.
            for node, prior in zip(nodes, prepared, strict=True):
                if prior is None or prior["previous"] is None:
                    continue
                for prop, old in prior["previous"].items():
                    if prop.startswith(RESERVED_PREFIX) or not isinstance(old, str):
                        continue
                    new = prior["current"].get(prop)
                    if isinstance(new, str) and len(old) >= 200 and old != new and old in new:
                        warnings.append(
                            f"Node {make_node_id(node.label, node.key)}: the new '{prop}' value "
                            "contains the prior value verbatim; that version is already retained "
                            "in history. Embedding it duplicates storage and future read tokens."
                        )
            edge_summary = (
                _upsert_edges(engine, config, UpsertEdgesRequest(edges=edges))
                if edges
                else MutationSummary()
            )
            history = {}
            for node, prior in zip(nodes, prepared, strict=True):
                identity = make_node_id(node.label, node.key)
                if prior is not None:
                    history[identity] = "created" if prior["previous"] is None else "recorded"
                else:
                    history[identity] = (
                        "not_recorded" if (node.label, node.key) in untracked_exists else "created"
                    )
            summary = MutationSummary(
                nodes=len(nodes),
                edges=len(edges),
                warnings=warnings + node_summary.warnings + edge_summary.warnings,
                operation_id=req.operation_id,
                history=history,
            )
            if req.operation_id or any(
                target.expected is not None for target in targets
            ):
                summary.revisions = {t.identity: t.revision(engine) for t in targets}
            receipt_bytes = json_bytes(summary, MAX_RESPONSE_BYTES, "mutation_response_bytes")
            if req.operation_id:
                count, chars = engine.execute(f"MATCH (o:{OPERATIONS_TABLE}) RETURN count(o), coalesce(sum(size(o.result) + size(o.id) + size(o.digest)), 0)").rows[0]
                hint = "Retry existing operation IDs normally. Receipt capacity is full for new IDs; preserve this database and continue in a new graph. Receipts are never silently expired."
                check_size("operation_receipts", count + 1, MAX_RECEIPTS, hint=hint)
                check_size("operation_receipt_bytes", chars * 4 + receipt_bytes + len(req.operation_id.encode()) + 64, MAX_RECEIPT_BYTES, hint=hint)
                engine.execute_write(
                    f"CREATE (o:{OPERATIONS_TABLE} {{id: $id, digest: $digest, result: $result}})",
                    {
                        "id": req.operation_id,
                        "digest": f"{RECEIPT_FLAGS}:{digest}",
                        "result": summary.model_dump_json(),
                    },
                )
            return summary
