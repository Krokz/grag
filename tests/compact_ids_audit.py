"""Read-only audit of a graph used with the V3 (7ac0cb4) or V4 (e660815) compact-ID experiments.

V3 expanded any "<repo name>-<8+ hex>" segment in MCP edge endpoint keys and
get_context IDs, whatever the label, to a full repository key. A write made then
may have stored an edge on the wrong node. This lists what to review; it never
changes the graph, because only the person who made a write knows what it meant.

    PYTHONPATH=src python tests/compact_ids_audit.py /path/to/memory.lbdb [--json]

Reports, for every relationship with an endpoint outside the code labels whose key
starts with a current full repository key, both endpoints and the relationship type
("suspect_edges"); and every non-code node keyed that way ("review_nodes"). Such
keys can be legitimate user data: review, do not bulk-rewrite.

V4 expanded aliases only in code-label slots, but checked only Repo keys for an
exact match. So:

* "v4_shadowed_literals": a code-label node whose key starts with an alias-shaped
  repository part that is not itself a Repo key but prefixes one (a literal key
  equal to a displayed alias). V4 sent references to it to its full-key "twin";
  every relationship on that twin from a non-code node is listed for review.
* "edges_from_memory_to_code": every relationship between a non-code node and a
  code node. V4 also bound an alias from an earlier reply to whichever repository
  matched at write time, which no stored data can reveal after the fact; if you
  wrote such edges with V4 on across a reindex or checkout move, review this list.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from grag.config import GragConfig
from grag.core.compact_ids import _ALIAS, _FULL, CODE_LABELS, repo_keys
from grag.core.types import QueryRequest
from grag.service import GragService

PAGE = 500


def _starts_with_repo(key: str, keys: list[str]) -> str | None:
    return next((k for k in keys if key == k or key.startswith(k + ":")), None)


def audit(db: Path) -> dict:
    svc = GragService(GragConfig(db_path=db))
    try:
        keys = repo_keys(svc.engine)
        suspects, review, seen = [], [], set()
        skip = 0
        while True:
            resp = svc.cypher_query(QueryRequest(
                cypher=f"MATCH (a)-[e]->(b) RETURN a, e, b SKIP {skip} LIMIT {PAGE}", limit=PAGE))
            for edge in resp.subgraph.edges:
                ends = []
                for end in (edge.source, edge.target):
                    label, _, key = end.partition(":")
                    if label not in CODE_LABELS and (repo := _starts_with_repo(key, keys)):
                        ends.append({"endpoint": end, "repo_key": repo})
                if ends:
                    suspects.append({"type": edge.type, "source": edge.source, "target": edge.target, "flagged": ends})
            if len(resp.rows) < PAGE:
                break
            skip += PAGE
        skip = 0
        while True:
            resp = svc.cypher_query(QueryRequest(cypher=f"MATCH (n) RETURN n SKIP {skip} LIMIT {PAGE}", limit=PAGE))
            for node_id in resp.subgraph.node_map():
                label, _, key = node_id.partition(":")
                if node_id not in seen and label not in CODE_LABELS and _starts_with_repo(key, keys):
                    seen.add(node_id)
                    review.append(node_id)
            if len(resp.rows) < PAGE:
                break
            skip += PAGE
        shadowed = _v4_shadowed(svc, keys)
        return {"database": str(db), "repo_keys": len(keys), "suspect_edges": suspects, "review_nodes": sorted(review),
                "v4_shadowed_literals": shadowed, "edges_from_memory_to_code": _memory_to_code(svc),
                "changed": False}
    finally:
        svc.close()


def _rows(svc: GragService, cypher: str) -> list[list]:
    out, skip = [], 0
    while True:
        rows = svc.engine.execute(f"{cypher} SKIP {skip} LIMIT {PAGE}").rows
        out += rows
        if len(rows) < PAGE:
            return out
        skip += PAGE


def _v4_shadowed(svc: GragService, keys: list[str]) -> list[dict]:
    tables = {str(r[0]) for r in svc.engine.execute("CALL SHOW_TABLES() RETURN name").rows}
    found = []
    for label in sorted(CODE_LABELS - {"Repo"} & tables):
        for (key,) in _rows(svc, f"MATCH (n:{label}) RETURN n.id ORDER BY n.id"):
            repo, sep, rest = str(key).partition(":")
            m = _ALIAS.match(repo)
            if not sep or repo in keys or _FULL.match(repo) or not m:
                continue
            for full in keys:
                f = _FULL.match(full)
                if f and f["name"] == m["name"] and f["hex"].startswith(m["hex"]):
                    twin = f"{full}:{rest}"
                    edges = [{"type": t, "other": f"{ol[0]}:{oid}", "direction": d}
                             for d, q in (("in", f"MATCH (o)-[e]->(n:{label}) WHERE n.id = $k RETURN label(e), label(o), o.id"),
                                          ("out", f"MATCH (n:{label})-[e]->(o) WHERE n.id = $k RETURN label(e), label(o), o.id"))
                             for t, ol, oid in ((r[0], [r[1]], r[2]) for r in svc.engine.execute(q, {"k": twin}).rows)
                             if ol[0] not in CODE_LABELS]
                    found.append({"literal": f"{label}:{key}", "twin": f"{label}:{twin}", "twin_edges_from_memory": edges})
    return found


def _memory_to_code(svc: GragService) -> list[dict]:
    rows = _rows(svc, "MATCH (a)-[e]->(b) RETURN label(a), a.id, label(e), label(b), b.id ORDER BY a.id, b.id")
    return [{"source": f"{la}:{a}", "type": t, "target": f"{lb}:{b}"} for la, a, t, lb, b in rows
            if (la in CODE_LABELS) != (lb in CODE_LABELS)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("db", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.db), indent=2))
