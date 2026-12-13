"""Per-case diff of two retrieval judge reports (REST or MCP).

    python tests/retrieval_diff.py before.json after.json [--json]

Reports gained, lost and unchanged cases per metric, plus the first failing
stage of each changed case when both reports carry diagnoses. Refuses reports
built from different corpora, judgments, code gold, surfaces or case matrices.
Exit status 1 means at least one metric was lost; 2 means a metric is present in
one input only (listed, never counted as a gain or loss) unless --allow-absent.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

IDENTITY = ("corpus_commit", "corpus_sha256", "judgments_sha256", "code_gold_sha256", "source_policy", "surface")
METRICS = ("candidate_hit", "top1_useful", "packed_navigation_hit", "selected_first_useful")


def _key(row: dict) -> tuple:
    return row["scope"], row["case"], row["hops"], row["budget"]


def _cases(report: dict) -> dict[tuple, dict]:
    cases: dict[tuple, dict] = {}
    for row in report["results"]:
        if _key(row) in cases:
            raise ValueError(f"Duplicate case {_key(row)}")
        cases[_key(row)] = row
    return cases


def _better(metric: str, old, new) -> bool | None:
    if metric == "selected_first_useful":
        if old == new:
            return None
        return new is not None and (old is None or new < old)
    if bool(old) == bool(new):
        return None
    return bool(new)


def diff(before: dict, after: dict) -> dict:
    for key in IDENTITY:
        if before.get(key) != after.get(key):
            raise ValueError(f"Incomparable reports: {key} differs")
    old, new = _cases(before), _cases(after)
    if old.keys() != new.keys():
        raise ValueError("Incomparable reports: case matrices differ")
    changes, unchanged, absent = [], 0, []
    for key in sorted(old):
        a, b = old[key], new[key]
        if a["query"] != b["query"]:
            raise ValueError(f"Incomparable reports: query changed for {key}")
        row_changed = False
        for gold, x, y in (("mixed", a, b), ("code", a.get("code_navigation", {}), b.get("code_navigation", {}))):
            for metric in (*METRICS, "prepack_relevant_ids") if gold == "code" else METRICS:
                if metric not in x or metric not in y:
                    if metric in x or metric in y:  # present on one side only: incomparable, reported
                        absent.append({"case": list(key), "gold": gold, "metric": metric,
                                       "missing_from": "after" if metric in x else "before"})
                    continue
                verdict = _better(metric, x[metric] if metric != "prepack_relevant_ids" else bool(x[metric]),
                                  y[metric] if metric != "prepack_relevant_ids" else bool(y[metric]))
                if verdict is None:
                    continue
                row_changed = True
                stage = "code_diagnosis" if gold == "code" else "diagnosis"
                changes.append({"case": list(key), "gold": gold, "metric": metric,
                                "kind": "gain" if verdict else "loss",
                                "before": x[metric] if metric != "prepack_relevant_ids" else bool(x[metric]),
                                "after": y[metric] if metric != "prepack_relevant_ids" else bool(y[metric]),
                                "stage": [a.get(stage), b.get(stage)]})
        unchanged += not row_changed
    counts = Counter(c["kind"] for c in changes)
    return {"cases": len(old), "unchanged_cases": unchanged,
            "gained": counts.get("gain", 0), "lost": counts.get("loss", 0), "changes": changes,
            "absent": absent}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--allow-absent", action="store_true",
                        help="exit 0/1 on gains/losses even when a metric is present in one input only (default: exit 2)")
    args = parser.parse_args()
    result = diff(json.loads(args.before.read_text(encoding="utf-8")), json.loads(args.after.read_text(encoding="utf-8")))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for c in result["changes"]:
            print(c["kind"], *c["case"], c["gold"], c["metric"], c["before"], "->", c["after"],
                  "stage", " -> ".join(str(s) for s in c["stage"]))
        for a in result["absent"]:
            print("absent", *a["case"], a["gold"], a["metric"], "missing from", a["missing_from"])
        print(f"{result['cases']} cases | {result['unchanged_cases']} unchanged | "
              f"{result['gained']} metric gains | {result['lost']} metric losses | "
              f"{len(result['absent'])} metrics present in one input only (not compared)")
    if result["absent"] and not args.allow_absent:
        return 2
    return int(result["lost"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
