"""Calibrate push-brief selection against real local embeddings.

Builds a disposable graph from tests/fixtures/push_brief_calibration.json, runs
grag.brief.select on every prompt with the embedder on, and reports, per gate, how
often the right record (or, for negatives, nothing) is injected. It then sweeps the
semantic floor, margin and veto on the dev split and reports the holdout at the chosen
point next to the shipped constants (which may differ: the fixture is small, so they
keep headroom above the nearest negatives). Needs the embed-local extra with
BAAI/bge-small-en-v1.5 cached:

    python tests/brief_calibration.py [--output report.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "push_brief_calibration.json"


def run(model: str) -> list[dict]:
    os.environ.setdefault("GRAG_EMBED_PROVIDER", "fastembed")
    os.environ["GRAG_EMBED_MODEL"] = model
    os.environ["GRAG_AUTO_REFRESH_CODE"] = "0"
    os.environ["GRAG_EMBED_IN_BACKGROUND"] = "0"
    from grag import brief
    from grag.client import GraphClient
    from grag.config import GragConfig
    from grag.core.types import DefineSchemaRequest, UpsertNode, UpsertNodesRequest

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="grag-brief-cal-"))
    config = GragConfig.from_env()
    config.db_path = tmp / "cal.lbdb"
    rows = []
    with GraphClient(config) as client:
        client.call("define_schema", DefineSchemaRequest(preset="memory"))
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label=r["label"], key=r["key"],
            properties={k: v for k, v in r.items() if k not in ("label", "key")}) for r in data["records"]]))
        for item in data["prompts"]:
            _, diag = brief.select(client, item["prompt"], cwd=str(tmp))
            rows.append({**item, "lexical": next((c["id"] for c in diag if c.get("lexical")), None),
                         "similarity": {c["id"]: c["similarity"] for c in diag if c.get("similarity") is not None},
                         "candidates": diag})
    return rows


def decide(row: dict, point: tuple[float, float, float] | None) -> str | None:
    from grag.brief import decide as gate

    if point is None:
        return row["lexical"]
    floor, margin, veto = point
    return gate(row["lexical"], row["similarity"], (floor, veto), margin)[0]


def score(rows: list[dict], point: tuple[float, float, float] | None) -> dict:
    pos = [r for r in rows if r["expect"]]
    neg = [r for r in rows if not r["expect"]]
    picks = [(r, decide(r, point)) for r in rows]
    return {
        "positives": len(pos), "hits": sum(p == r["expect"] for r, p in picks if r["expect"]),
        "wrong_record": sum(p is not None and p != r["expect"] for r, p in picks if r["expect"]),
        "negatives": len(neg), "false_injections": sum(p is not None for r, p in picks if not r["expect"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="BAAI/bge-small-en-v1.5")
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    rows = run(args.model)
    dev = [r for r in rows if r["split"] == "dev"]
    hold = [r for r in rows if r["split"] == "holdout"]
    # Choose on dev: no false injection and no wrong record, then most hits. Among the
    # floors that tie, take the middle one rather than the edge nearest a dev example.
    best: tuple[int, float, float, float] | None = None
    for margin in (0.02, 0.04, 0.06, 0.08, 0.10):
        for veto in (0.0, 0.55, 0.60, 0.65):
            results = []
            for f in range(55, 96):
                s = score(dev, (f / 100, margin, veto))
                if s["false_injections"] + s["wrong_record"] == 0:
                    results.append((s["hits"], f / 100))
            if not results:
                continue
            top = max(h for h, _ in results)
            floors = sorted(f for h, f in results if h == top)
            candidate = (top, floors[len(floors) // 2], margin, veto)
            if best is None or candidate[0] >= best[0]:  # ties: the larger margin and veto
                best = candidate
    point = best[1:] if best else None
    from grag import brief

    shipped = (brief.SEMANTIC_MIN[args.model], brief.SEMANTIC_MARGIN, brief.SEMANTIC_VETO[args.model])
    report = {
        "shipped": dict(zip(("floor", "margin", "veto"), shipped, strict=True)),
        "shipped_scores": {"dev": score(dev, shipped), "holdout": score(hold, shipped)},
        "model": args.model,
        "lexical_only": {"dev": score(dev, None), "holdout": score(hold, None)},
        "dev_sweep": dict(zip(("floor", "margin", "veto"), point, strict=True)) if point else None,
        "dev_sweep_scores": {"dev": score(dev, point), "holdout": score(hold, point)},
        "rows": [{k: r[k] for k in ("split", "prompt", "expect", "lexical")}
                 | {"picked": decide(r, shipped), "similarity": r["similarity"]} for r in rows],
    }
    text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
