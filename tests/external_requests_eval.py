"""Opt-in second corpus: code navigation on a pinned Requests release.

Not collected by pytest and never downloads anything. Point it at the
``src/requests`` folder of Requests v2.32.5 (git tag v2.32.5, commit
b25c87d7cb8d6a18a37fa12442b5f883f9e41741, or the PyPI sdist):

    python tests/external_requests_eval.py /path/to/requests/src/requests --output requests.json
    python tests/external_requests_eval.py ... --output after.json --compare requests.json

Ten behavior questions, each targeting one function, were written for an audit
with the source in view; other answers can be useful too. ``exact`` queries the
symbol name (symbol lookup), ``question`` asks in prose (behavior question), and
``function`` adds the Function label filter. ``prepack`` records whether the
target reached the retrieved graph before packing; ``cited`` whether the reply
carries it with a source and line that point at its ``def``. This measures
local retrieval only, not agent answers or end-to-end savings.

Replies cite absolute source paths, so a longer checkout path costs tokens and,
at a budget edge, changes what fits. Each run therefore copies the sources
(hashes checked) into its own new temporary folder, at a path of exactly
``STAGE_CHARS`` characters; citations resolve to those staged files, and the
run removes only the folder it created. Code IDs derive from the checkout path,
so the run gives the fixture one logical repository identity (the production
``<name>-<64 hex>`` form, hashed from the fixture's version and source hashes
instead of the temporary path). Results are then the same whatever the checkout
path or temporary root, and parallel runs never share files.
``response_token_estimate`` is the real wire cost at that path length.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
from pathlib import Path
from unittest.mock import patch

import grag
from grag.config import GragConfig
from grag.core.types import CodeIngestRequest, SearchRequest
from grag.retrieval import search
from grag.service import GragService

VERSION = "2.32.5"
QUESTIONS = {
    "should_strip_auth": "Where is the decision made to drop Authorization when a redirect changes hosts?",
    "raise_for_status": "Where do bad HTTP response codes turn into exceptions?",
    "iter_lines": "How can I stream a response one line at a time?",
    "guess_json_utf": "What detects the character encoding of a JSON payload from its first bytes?",
    "extract_cookies_to_jar": "Where are response cookies copied into the cookie jar?",
    "parse_header_links": "Where does the library parse the Link header for pagination?",
    "select_proxy": "Which function picks a proxy for a URL from the proxy mapping?",
    "get_netrc_auth": "How are credentials read from the netrc file?",
    "check_header_validity": "Where are invalid header names or values rejected?",
    "prepare_content_length": "Where is Content-Length set based on the request body?",
}
MODES = ("exact", "question", "function")
# Length of the staged package path (…/requests). Fits the default temporary
# folder on Linux, macOS and Windows; a longer TMPDIR is refused, not padded over.
STAGE_CHARS = 96


def stage(source: Path, root: Path) -> Path:
    """Copy the pinned *.py sources to <root>/<padding>/requests, a path of exactly
    STAGE_CHARS characters, and verify the copies byte for byte."""
    base = root.resolve()
    pad = STAGE_CHARS - len(str(base / "p" / "requests")) + 1
    if pad < 1:
        raise SystemExit(f"Temporary folder {base} is too long for {STAGE_CHARS}-character staging; "
                         "point TMPDIR at a shorter folder.")
    target = base / ("p" * pad) / "requests"
    target.mkdir(parents=True)
    for path in sorted(source.glob("*.py")):
        shutil.copy2(path, target / path.name)
        if (target / path.name).read_bytes() != path.read_bytes():
            raise SystemExit(f"Staged copy of {path.name} differs from the source")
    assert len(str(target)) == STAGE_CHARS
    return target


def fixture_identity(files: dict[str, str]) -> str:
    """The fixture's logical repository key: the production form, independent of paths."""
    digest = hashlib.sha256(json.dumps({"requests": VERSION, "files": files}, sort_keys=True).encode()).hexdigest()
    return f"requests-{digest}"


def _installed() -> str:
    try:
        return f"gragdb {dist_version('gragdb')} ({grag.__version__} from {Path(grag.__file__).parent})"
    except PackageNotFoundError:
        return f"source {grag.__version__} from {Path(grag.__file__).parent}"


def _is_target(node, name: str) -> bool:
    return node.label == "Function" and node.id.rsplit("#", 1)[-1].rsplit(".", 1)[-1] == name


def _cited(node, name: str) -> bool:
    source, line = node.properties.get("_source"), node.properties.get("line_start")
    if not (isinstance(source, str) and isinstance(line, int) and Path(source).is_file()):
        return False
    lines = Path(source).read_text(encoding="utf-8").splitlines()
    return 1 <= line <= len(lines) and f"def {name}(" in lines[line - 1]


def evaluate(source: Path, *, budgets=(2000, 4000), hops=(0, 1)) -> dict:
    version = {}
    exec((source / "__version__.py").read_text(encoding="utf-8"), version)  # noqa: S102 — trusted pinned checkout
    if version.get("__version__") != VERSION:
        raise SystemExit(f"Expected Requests {VERSION}, found {version.get('__version__')}")
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.glob("*.py"))}
    rows = []
    identity = fixture_identity(files)
    # This run's own folder (never a shared name): staged sources and database.
    with tempfile.TemporaryDirectory(prefix="grag-requests-") as work:
        staged = stage(source, Path(work) / "s")
        for name, digest in files.items():
            if hashlib.sha256((staged / name).read_bytes()).hexdigest() != digest:
                raise SystemExit(f"Staged copy of {name} changed")
        service = GragService(GragConfig(db_path=Path(work) / "requests.lbdb", buffer_pool_size=128 * 1024**2))
        try:
            with patch("grag.ingest.code._repo_id", lambda root: identity):
                service.ingest_code(CodeIngestRequest(paths=[str(staged)]))
            # Replies print creation times, and one that falls on a whole second prints
            # without its fraction: a shorter reply, so a token difference between runs.
            for label in ("Repo", "Module", "Class", "Function"):
                service.engine.execute_write(
                    f"MATCH (n:{label}) SET n._created_at = timestamp('2026-01-01 00:00:00.123')")
            for name, question in QUESTIONS.items():
                for mode in MODES:
                    for hop in hops:
                        for budget in budgets:
                            req = SearchRequest(query=name if mode == "exact" else question, top_k=8, hops=hop,
                                                token_budget=budget, labels=["Function"] if mode == "function" else None)
                            with patch.object(search, "pack_search_response", wraps=search.pack_search_response) as packing:
                                resp = service.search_knowledge(req, surface="mcp")
                            before = packing.call_args.args[0]
                            seeds = [s.node.id for s in resp.seeds]
                            rows.append({
                                "case": name, "mode": mode, "hops": hop, "budget": budget,
                                "prepack": any(_is_target(n, name) for n in before.nodes),
                                "cited": any(_is_target(n, name) and _cited(n, name) for n in resp.subgraph.nodes),
                                "top1": bool(seeds) and any(_is_target(n, name) for n in resp.subgraph.nodes if n.id == seeds[0]),
                                "response_token_estimate": resp.response_token_estimate,
                            })
        finally:
            service.close()
    summary = {}
    for row in rows:
        key = f"{row['mode']} hops={row['hops']} budget={row['budget']}"
        entry = summary.setdefault(key, {"cases": 0, "prepack": 0, "cited": 0, "top1": 0})
        entry["cases"] += 1
        for metric in ("prepack", "cited", "top1"):
            entry[metric] += row[metric]
    return {"requests_version": VERSION, "files": files, "staged_path_chars": STAGE_CHARS,
            "fixture_identity": identity, "installed": _installed(),
            "settings": {"budgets": list(budgets), "hops": list(hops), "modes": list(MODES),
                         "questions": hashlib.sha256(json.dumps(QUESTIONS, sort_keys=True).encode()).hexdigest()},
            "results": rows, "summary": summary}


METRICS = ("prepack", "cited", "top1")
SETTINGS = ("requests_version", "files", "staged_path_chars", "fixture_identity", "settings", "installed")


def _rows(report: dict) -> tuple[dict, list]:
    rows: dict = {}
    duplicates = []
    for row in report["results"]:
        key = (row["case"], row["mode"], row["hops"], row["budget"])
        if key in rows:
            duplicates.append(list(key))
        rows[key] = row
    return rows, duplicates


def diff(before: dict, after: dict) -> dict:
    """Per-row pairing of two reports: incompatible settings, missing and duplicate
    rows, and every metric or token-estimate difference."""
    incompatible = sorted(k for k in SETTINGS if before.get(k) != after.get(k))
    old, old_dup = _rows(before)
    new, new_dup = _rows(after)
    paired = sorted(old.keys() & new.keys())
    changes = [{"row": list(key), "metric": metric, "before": old[key][metric], "after": new[key][metric]}
               for key in paired for metric in (*METRICS, "response_token_estimate")
               if old[key].get(metric) != new[key].get(metric)]
    return {"incompatible": incompatible, "paired": len(paired),
            "missing_after": [list(k) for k in sorted(old.keys() - new.keys())],
            "missing_before": [list(k) for k in sorted(new.keys() - old.keys())],
            "duplicates_before": old_dup, "duplicates_after": new_dup,
            "metric_changes": [c for c in changes if c["metric"] != "response_token_estimate"],
            "token_estimate_changes": [c for c in changes if c["metric"] == "response_token_estimate"]}


def identical(result: dict) -> bool:
    return not any(result[k] for k in ("incompatible", "missing_after", "missing_before", "duplicates_before",
                                       "duplicates_after", "metric_changes", "token_estimate_changes"))


def compare(before: dict, after: dict) -> list[str]:
    result = diff(before, after)
    if result["incompatible"]:
        raise SystemExit(f"Incomparable: {', '.join(result['incompatible'])} differ")
    lines = [f"MISSING {k} in {side}" for side in ("after", "before") for k in result[f"missing_{side}"]]
    lines += [f"DUPLICATE {k} in {side}" for side in ("before", "after") for k in result[f"duplicates_{side}"]]
    losses = 0
    for change in result["metric_changes"]:
        losses += bool(change["before"]) and not change["after"]
        lines.append(f"{'LOST' if change['before'] else 'GAINED'} {change['metric']} {tuple(change['row'])}")
    lines.append(f"{len(result['token_estimate_changes'])} token-estimate changes over {result['paired']} paired rows")
    lines.append(f"{losses} losses")
    return lines


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path, help="Requests v2.32.5 src/requests folder")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare", type=Path, help="An earlier output to diff per case")
    args = parser.parse_args()
    report = evaluate(args.source.resolve())
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    if args.compare:
        lines = compare(json.loads(args.compare.read_text(encoding="utf-8")), report)
        print("\n".join(lines))
        sys.exit(1 if not lines[-1].startswith("0 ") or any(x.startswith(("MISSING", "DUPLICATE")) for x in lines)
                 else 0)
