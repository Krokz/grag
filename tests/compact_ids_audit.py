"""Read-only audit of a graph used with the V3 compact-ID experiment (7ac0cb4).

V3 expanded any "<repo name>-<8+ hex>" segment in MCP edge endpoint keys and
get_context IDs, whatever the label, to a full repository key. A write made then
may have stored an edge on the wrong node. This lists what to review; it never
changes the graph, because only the person who made a write knows what it meant.

    PYTHONPATH=src python tests/compact_ids_audit.py /path/to/memory.lbdb [--json]

Reports, for every relationship with an endpoint outside the code labels whose key
starts with a current full repository key, both endpoints and the relationship type
("suspect_edges"); and every non-code node keyed that way ("review_nodes"). Such
keys can be legitimate user data: review, do not bulk-rewrite.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from grag.config import GragConfig
from grag.core.compact_ids import CODE_LABELS, repo_keys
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
        return {"database": str(db), "repo_keys": len(keys), "suspect_edges": suspects, "review_nodes": sorted(review),
                "changed": False}
    finally:
        svc.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("db", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.db), indent=2))
