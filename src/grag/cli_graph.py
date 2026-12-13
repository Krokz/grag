"""Small command adapters over the existing graph contracts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import uuid4

from grag.client import GraphClient
from grag.config import GragConfig
from grag.core.errors import ConfigurationError, NotFoundError
from grag.core.ident import validate_identifier
from grag.core.types import (
    ContextRequest,
    DefineSchemaRequest,
    EvidenceUpdate,
    NodeTableSpec,
    PropertySpec,
    QueryRequest,
    SearchRequest,
    UpsertNode,
    UpsertNodesRequest,
    make_node_id,
    split_node_id,
)
from grag.project_identity import project_root


def _node_schema(client: GraphClient, node_id: str) -> tuple[str, str, str]:
    label, key = split_node_id(node_id)
    if not label or ":" not in node_id or not key:
        raise ConfigurationError("Use a complete Label:key node ID from a saved result or search.")
    validate_identifier(label)
    schema = client.call("describe_schema")
    table = next((table for table in schema["node_tables"] if table["name"] == label), None)
    if table is None:
        raise NotFoundError(f"Unknown node label: {label}")
    primary = next((prop["name"] for prop in table["properties"] if prop["is_primary_key"]), None)
    if primary is None:
        raise ConfigurationError(f"{label} has no declared primary key.")
    return label, key, validate_identifier(primary)


def _inspect(client: GraphClient, args: argparse.Namespace) -> dict:
    label, key, primary = _node_schema(client, args.node_id)
    # JSON quoting produces a Cypher string literal, including quotes, slashes
    # and controls. Only validated schema identifiers enter the query as syntax.
    literal = json.dumps(key, ensure_ascii=False)
    result = client.call("cypher_query", QueryRequest(
        cypher=f"MATCH (n:{label}) WHERE n.{primary}={literal} RETURN n", limit=1,
        freshness=args.freshness,
    ))
    if not result["rows"]:
        raise NotFoundError(f"Node not found: {args.node_id}")
    if result["truncated"]:
        raise ConfigurationError("Node inspection was incomplete; no revision was selected.")
    node = result["rows"][0][0]
    node_id = make_node_id(label, node[primary])
    if args.revision is not None:
        return {"node_id": node_id, "database": client.target, "sequence": args.revision,
                "evidence_policy": "all", "node": _snapshot(client, node_id, args.revision)}
    inspected = {"node_id": node_id, "database": client.target,
                 "revision": node["_revision"], "freshness": result["freshness"],
                 "evidence_policy": "all",
                 "node": {key: value for key, value in node.items()
                          if key not in {"_ID", "_LABEL"} and value is not None}}
    if args.history:
        history = client.call("get_context", ContextRequest(
            node_ids=[node_id], history=True, history_before=args.history_before, evidence="all"))["history"]
        # The version a correction replaced is what callers compare against, so include it.
        current = node.get("_evidence_seq")
        earlier = [e["sequence"] for e in history["entries"] if current is None or e["sequence"] < current]
        if args.history_before is None and earlier:
            history["previous"] = {"sequence": earlier[0], "node": _snapshot(client, node_id, earlier[0])}
        inspected["history"] = history
    return inspected


def _snapshot(client: GraphClient, node_id: str, sequence: int) -> dict:
    reply = client.call("get_context", ContextRequest(
        node_ids=[node_id], revision=sequence, evidence="all", hops=0, token_budget=32_768))
    if reply["truncated"] or reply["omitted_properties"] or not reply["subgraph"]["nodes"]:
        raise ConfigurationError(f"Revision {sequence} of {node_id} did not fit in one reply; nothing was shown.",
                                 hint="Page it with get_context(revision=..., text_property=...).")
    return {key: value for key, value in reply["subgraph"]["nodes"][0]["properties"].items() if value is not None}


def _current_revision(client: GraphClient, label: str, key: str) -> str:
    """The node's current guard token, or "absent" when it does not exist yet."""
    _, _, primary = _node_schema(client, make_node_id(label, key))
    literal = json.dumps(key, ensure_ascii=False)
    result = client.call("cypher_query", QueryRequest(
        cypher=f"MATCH (n:{label}) WHERE n.{primary}={literal} RETURN n", limit=1))
    return result["rows"][0][0]["_revision"] if result["rows"] else "absent"


def _print_mutation(result: dict, client: GraphClient, args: argparse.Namespace, node_id: str) -> None:
    revisions = result.get("revisions", {})
    if revisions:
        node_id, revision = next(iter(revisions.items()))  # these CLI writes target one node
        result["revision"] = revision
    result.update(node_id=node_id, database=client.target)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return
    if result.get("replayed"):
        print(f"Replayed the earlier operation for {node_id}; inspect for current state.")
    elif args.cmd == "retire":
        print(f"Retracted {node_id} in {client.target}; content, relationships and history retained.")
    else:
        print(f"Saved {node_id} in {client.target}.")
    if result.get("revision"):
        print(f"Revision: {result['revision']}")
    kept = result.get("history", {}).get(node_id)
    if kept == "recorded":
        print(f"History: the previous version is kept; compare with 'grag inspect {node_id} --history'.")
    elif kept == "not_recorded":
        print("History: the previous version was overwritten; pass --reason or --track-history to keep it next time.")
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}")


def _anchor_notice(client: GraphClient) -> str | None:
    """Say so when a running owner predates checkout anchoring: the write succeeded, but
    checkout-relative citations in its source were not anchored."""
    if client.service is not None or client.capabilities.get("anchor_roots", 0) >= 1:
        return None
    return ("Note: the running grag server predates checkout anchoring, so file paths relative to this "
            "checkout were not anchored. Restart it (grag stop, then grag start) to enable freshness checks for them.")


def _refresh_brief(client: GraphClient) -> None:
    """Shared post-commit refresh of this checkout's push brief (remember and retire).
    The write is committed before this runs; a failure is reported, never undone."""
    from grag.brief import brief_dir, refresh

    target = brief_dir(Path.cwd())
    error = refresh(client, target)
    if error:
        print(f"Note: the write is saved, but the brief at {target} was not refreshed ({error}). "
              "The next prompt hook retries; 'grag brief sync' refreshes it now.", file=sys.stderr)


def _remember(client: GraphClient, args: argparse.Namespace) -> None:
    """Save or correct one memory. Preset-style tables take the text as `body` plus optional
    title/status/scope; other tables use the `id,text` convention. Omitted fields keep their values."""
    from grag.core.presets import PRESETS

    fields = {name: value for name, value in (("title", args.title), ("status", args.status), ("scope", args.scope))
              if value is not None}
    schema = client.call("describe_schema")
    existing = next((t for t in schema["node_tables"] if t["name"] == args.label), None)
    if existing:
        columns = {p["name"]: p for p in existing["properties"]}
        if not (columns.get("id", {}).get("is_primary_key") and columns["id"]["type"] == "STRING"):
            raise ConfigurationError(f"{args.label} has no STRING id key.", hint="Choose another --label or write through MCP.")
        text_column: str | None = "body" if columns.get("body", {}).get("type") == "STRING" else (
            "text" if columns.get("text", {}).get("type") == "STRING" else None)
        if args.text is not None and text_column is None:
            raise ConfigurationError(f"{args.label} has no body or text column.", hint="Choose another --label or write through MCP.")
        missing = sorted(name for name in fields if columns.get(name, {}).get("type") != "STRING")
        if missing:
            raise ConfigurationError(f"{args.label} has no STRING column for: {', '.join(missing)}.",
                                     hint=f"Declared properties: {sorted(c for c in columns if not c.startswith('_'))}.")
    else:
        if args.label in {spec.name for spec in PRESETS["memory"][1]}:
            raise ConfigurationError(f"{args.label} is a memory-preset label, but this graph has no such table.",
                                     hint="Run 'grag memory adopt' first.")
        if fields:
            raise ConfigurationError("--title, --status and --scope need an existing table with those columns.",
                                     hint="Run 'grag memory adopt' and use a preset label such as Decision.")
        if args.text is None:
            raise ConfigurationError("A new memory table needs the memory text.")
        text_column = "text"
        client.call("define_schema", DefineSchemaRequest(node_tables=[NodeTableSpec(
            name=args.label, primary_key="id", searchable=True, properties=[PropertySpec(name="text")])]))
    properties: dict[str, str] = ({text_column: args.text} if args.text is not None and text_column else {}) | fields
    if not properties:
        raise ConfigurationError("Nothing to save: give the memory text or --title/--status/--scope.")
    if args.text is None and not args.id:
        raise ConfigurationError("Updating fields without the memory text needs --id of the existing memory.")
    key = args.id or str(uuid4())
    # A new memory without --source records "grag remember"; an update keeps its provenance.
    # The owner decides which applies, so a retry sends the identical request.
    track = args.track_history or args.reason is not None
    expected = args.expected_revision
    if expected is None and (args.create_only or (track and not args.overwrite)):
        expected = "absent"
    observed = None
    if expected is None and track and args.overwrite:
        # Overwrite with history: guard against the revision read just now, so a
        # concurrent edit still conflicts instead of being lost. The read is an
        # attempt-local check, not caller intent, so an exact retry still replays.
        observed = _current_revision(client, args.label, key)
    result = client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
        label=args.label, key=key, properties=properties, source=args.source,
        create_source="grag remember" if args.source is None else None,
        expected_revision=expected, observed_revision=observed,
        evidence=EvidenceUpdate(reason=args.reason) if track else None,
    )], operation_id=args.operation_id, anchor_roots=[str(project_root())]))
    node_id = make_node_id(args.label, key)
    if result.get("history", {}).get(node_id) == "not_recorded" and not args.overwrite:
        result.setdefault("warnings", []).append(
            f"{node_id} already existed and was replaced without history or a revision guard; "
            "its previous text is not recoverable. Use --create-only to refuse existing IDs, "
            "--expected-revision (from grag inspect) for guarded edits, --track-history for "
            "history, or --overwrite to confirm a deliberate replacement and silence this warning."
        )
    _print_mutation(result, client, args, node_id)
    notice = _anchor_notice(client)
    if notice:
        print(notice, file=sys.stderr)
    _refresh_brief(client)


def preset_lines(report: dict, target: str) -> list[str]:
    """Human summary of one preset adoption."""
    before = report.get("previous_version")
    lines = [f"Memory preset v{report['version']} in {target}"
             + (f" (was v{before})." if before not in (None, report["version"]) else ".")]
    if report.get("created"):
        lines.append(f"Created: {', '.join(report['created'])}")
    if report.get("added"):
        lines.append(f"Added properties: {', '.join(report['added'])}")
    if not report.get("created") and not report.get("added"):
        lines.append("No changes needed.")
    lines.extend(f"Conflict (unchanged): {conflict}" for conflict in report.get("conflicts", []))
    return lines


def graph_command(args: argparse.Namespace, cfg: GragConfig) -> int:
    if args.cmd == "ingest":
        from grag.ingest.loaders import ingest_paths

        print(ingest_paths(cfg, [Path(p) for p in args.paths], sections=args.sections, json_mode=args.json_mode))
        return 0
    if args.cmd == "ingest-code":
        from grag.ingest.code import ingest_code_paths

        if not args.paths and not (args.root and args.replace_scope):
            raise ConfigurationError(
                "Provide source paths, or --root <registered-root> --replace-scope to remove a scope."
            )
        print(
            ingest_code_paths(
                cfg,
                [Path(p) for p in args.paths],
                calls=not args.no_calls,
                max_file_kb=args.max_file_kb,
                root=args.root,
                replace_scope=args.replace_scope,
            )
        )
        return 0
    if args.cmd == "remember" and args.operation_id and not args.id:
        raise ConfigurationError("remember --operation-id requires --id so retries address the same memory.")
    if args.cmd == "inspect" and args.history_before is not None and not args.history:
        raise ConfigurationError("--history-before continues a history listing; add --history.")
    if args.cmd == "remember" and args.overwrite and args.expected_revision:
        raise ConfigurationError("remember --overwrite replaces whatever is current; drop --expected-revision, "
                                 "or drop --overwrite to guard the edit.")
    if args.cmd == "remember" and args.create_only and (args.overwrite or args.expected_revision):
        raise ConfigurationError("remember --create-only cannot be combined with --overwrite or --expected-revision.")
    if args.cmd == "retire" and args.expected_revision == "absent":
        raise ConfigurationError("retire requires an existing revision token; use grag inspect Label:key first.")
    with GraphClient(cfg) as client:
        if args.cmd == "inspect":
            print(json.dumps(_inspect(client, args), ensure_ascii=False, indent=None if args.json else 2))
        elif args.cmd == "memory":
            result = client.call("define_schema", DefineSchemaRequest(preset="memory", allow_similar=args.allow_similar))
            if args.json:
                print(json.dumps(result["preset"], ensure_ascii=False))
            else:
                print("\n".join(preset_lines(result["preset"], client.target)))
        elif args.cmd == "retire":
            label, key, _ = _node_schema(client, args.node_id)
            result = client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
                label=label, key=key, source=args.source, expected_revision=args.expected_revision,
                evidence=EvidenceUpdate(state="retracted", superseded_by=None, reason=args.reason),
            )], operation_id=args.operation_id))
            _print_mutation(result, client, args, args.node_id)
            _refresh_brief(client)
        elif args.cmd == "remember":
            _remember(client, args)
        else:
            options = {
                "hops": args.hops,
                "token_budget": args.tokens,
                "freshness": args.freshness,
                "evidence": args.evidence,
            }
            result = (
                client.call(
                    "search_knowledge",
                    SearchRequest(query=args.query, labels=args.labels, **options),
                )
                if args.cmd == "search"
                else client.call(
                    "get_context", ContextRequest(node_ids=args.node_ids, history=args.history,
                                                  history_before=args.history_before, revision=args.revision, **options)
                )
            )
            print(
                json.dumps(result, ensure_ascii=False)
                if args.json
                else result["context"]
                + "\n\n"
                + json.dumps(
                    {
                        k: result[k]
                        for k in ("freshness", "truncated", "included_node_ids", "omitted_nodes",
                                  "omitted_edges", "omitted_properties", "expansion_limited",
                                  "evidence_policy", "excluded_evidence", "history")
                        if k in result and result[k] is not None
                    }
                )
            )
    return 0
