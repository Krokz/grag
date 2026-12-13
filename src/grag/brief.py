"""Push briefs (prototype): saved memory delivered to an agent without tool calls.

Deterministic Markdown views of memory records, in two delivery layers:

* universal: ``grag brief sync`` writes an index and one file per record. Any
  harness's rules file can point at the index; the agent opens files with its own
  file tools, so no MCP schema, tool search or skill load sits on the read path.
* hook: ``grag brief hook claude`` injects the index at session start and the
  records a prompt selects, with cited-file freshness computed at that moment.

A file written at sync time cannot know about later edits, so static briefs say
when freshness was checked; only a hook reports it live. Hooks fail open: any
error, timeout or lock conflict produces no output and exit status 0.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from itertools import pairwise
from pathlib import Path
from typing import Any

from grag.client import GraphClient
from grag.config import GragConfig
from grag.core.errors import GragError
from grag.core.source_anchors import changed_sources
from grag.core.types import ContextRequest, QueryRequest, SearchRequest, split_node_id
from grag.memory_view import PROSE_COLUMNS, TITLE_COLUMNS, MemoryListRequest

# The memory preset's labels, plus Memory: plain `grag remember` (no --label) writes there,
# and a saved memory that push never delivers would look like a lost write.
MEMORY_LABELS = ("Decision", "Insight", "Task", "Question", "Memory")
TITLE_CHARS = 80
HOOK_CHAR_LIMIT = 9_000  # Claude Code moves hook context over 10,000 characters to a file
PROMPT_CHARS = 4_000  # a pasted log must not blow the query or stem budget
PROMPT_WORDS = 300
INDEX_LIMIT = 30

# Gate candidate (a), frozen in audits/2026-09-24-push-brief-gate-protocol.md: lexical rules.
TOP_K = 3
MIN_DISTINCT_STEMS = 2
MAX_RECORDS = 1
# Semantic confidence, from the owner's embedder (raw query/record cosine), so only
# when embeddings are on. Calibrated for BAAI/bge-small-en-v1.5 on
# tests/fixtures/push_brief_calibration.json (python tests/brief_calibration.py):
# * a candidate clearing the floor and leading the runner-up by SEMANTIC_MARGIN is
#   chosen, also when the lexical rules missed it (a paraphrase) or chose another;
# * a lexical choice less similar than SEMANTIC_VETO is dropped (shared words only).
# Other models have other similarity scales, so a model without a calibrated floor
# keeps the lexical rules alone; GRAG_BRIEF_SEMANTIC_MIN sets one.
SEMANTIC_K = 5
SEMANTIC_MIN = {"BAAI/bge-small-en-v1.5": 0.67}
SEMANTIC_MARGIN = 0.06
SEMANTIC_VETO = {"BAAI/bge-small-en-v1.5": 0.60}
_PROJECT_MARKERS = (".git", "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "setup.py", "pom.xml",
                    "build.gradle")
_STOPWORDS = frozenset({
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but",
    "by", "can", "could", "did", "do", "does", "doing", "down", "during", "each", "few", "for",
    "from", "further", "had", "has", "have", "having", "he", "her", "here", "hers", "herself",
    "him", "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself", "just",
    "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of", "off", "on", "once",
    "only", "or", "other", "our", "ours", "ourselves", "out", "over", "own", "same", "she",
    "should", "so", "some", "such", "than", "that", "the", "their", "theirs", "them", "themselves",
    "then", "there", "these", "they", "this", "those", "through", "to", "too", "under", "until",
    "up", "very", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom",
    "why", "will", "with", "would", "you", "your", "yours", "yourself", "yourselves",
})
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


def _words(text: str) -> list[str]:
    return [w for w in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()) if w not in _STOPWORDS]


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _stems(client: GraphClient, words: set[str]) -> dict[str, str]:
    """Snowball stems from the owner, matching grag's FTS stemmer."""
    if not words:
        return {}
    terms = ", ".join(_literal(w) for w in sorted(words))
    rows = client.call("cypher_query", QueryRequest(
        cypher=f"UNWIND [{terms}] AS term RETURN term, stem(term, 'english')", limit=len(words)))["rows"]
    return dict(rows)


def _first(props: dict[str, Any], names: tuple[str, ...]) -> str | None:
    """The first of `names` holding text, so records written before the memory preset
    (name/rationale rather than title/body) read like preset ones."""
    return next((p for p in names if isinstance(props.get(p), str) and props[p].strip()), None)


def _title(props: dict[str, Any]) -> str:
    """The record's title, or for a title-less record (a plain `grag remember` Memory) the
    first sentence of its text, cut at a word near TITLE_CHARS."""
    name = _first(props, TITLE_COLUMNS)
    if name:
        return props[name].strip()
    prose = _first(props, PROSE_COLUMNS)
    return _headline(props[prose]) if prose else ""


def _headline(text: str) -> str:
    text = " ".join(text.split())
    sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    if len(sentence) <= TITLE_CHARS:
        return sentence
    return sentence[:TITLE_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _about(props: dict[str, Any]) -> str:
    return " ".join((_title(props), str(props.get("scope") or "")))


def context_words(cwd: str | None) -> set[str]:
    """Words naming the checkout: its project root and the project directories directly
    inside it. They name where the user works, not what a prompt is about."""
    if not cwd:
        return set()
    path = Path(cwd).expanduser().resolve()
    root = next((p for p in [path, *path.parents] if (p / ".git").exists()), path)
    names = [root.name]
    try:
        children = sorted(root.iterdir())[:500]
    except OSError:
        children = []
    names += [c.name for c in children if c.is_dir() and any((c / m).exists() for m in _PROJECT_MARKERS)]
    words: set[str] = set()
    for name in names:
        for word in _WORDS.findall(name.casefold()):
            words.add(word)
            words.update(re.findall(r"[^\W\d_]+|\d+", word))
    return words


def _bigrams(stems: list[str], context: set[str]) -> set[tuple[str, str]]:
    return {(a, b) for a, b in pairwise(stems) if a not in context and b not in context}


def semantic_thresholds(model: str | None) -> tuple[float, float] | None:
    """(floor, veto) calibrated for `model`, or None when it has none."""
    override = os.environ.get("GRAG_BRIEF_SEMANTIC_MIN")
    if override:
        with suppress(ValueError):
            floor = float(override)
            return floor, floor - 0.07
    if (model or "") not in SEMANTIC_MIN:
        return None
    return SEMANTIC_MIN[model or ""], SEMANTIC_VETO[model or ""]


def decide(lexical: str | None, similarity: dict[str, float], thresholds: tuple[float, float] | None,
           margin: float = SEMANTIC_MARGIN) -> tuple[str | None, str | None]:
    """The one record to inject and the gate that chose it ("semantic" or "lexical")."""
    if thresholds is None or not similarity:
        return lexical, "lexical" if lexical else None
    floor, veto = thresholds
    ranked = sorted(similarity.items(), key=lambda kv: (-kv[1], kv[0]))
    best, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else -1.0
    if score >= floor and score - runner_up >= margin:
        return best, "semantic"
    if lexical and similarity.get(lexical, -1.0) >= veto:
        return lexical, "lexical"
    return None, None


def select(client: GraphClient, prompt: str, labels: tuple[str, ...] = MEMORY_LABELS, *,
           cwd: str | None = None) -> tuple[list[dict], list[dict]]:
    """Records a prompt selects, plus per-candidate diagnostics.

    Candidates are the top search hits among memory labels, read in full. Two gates:

    * lexical (the frozen gate): among the first TOP_K, a candidate with enough prompt
      stems in its title/scope that no other candidate has, or with a title word pair the
      prompt repeats and no other title has. Words naming the checkout never count.
    * semantic (see decide): the candidate most similar to the prompt, if it clears the
      model's calibrated floor and leads the runner-up by SEMANTIC_MARGIN, so an ambiguous
      match injects nothing; a lexical choice the embedding finds dissimilar is dropped.

    At most MAX_RECORDS are chosen either way, so the injection budget is unchanged.
    """
    if len(prompt) > PROMPT_CHARS:  # keep both ends: a request may precede or follow a pasted log
        prompt = prompt[: PROMPT_CHARS // 2] + "\n" + prompt[-(PROMPT_CHARS // 2):]
    reply = client.call("search_knowledge", SearchRequest(
        query=prompt, labels=list(labels), hops=0, top_k=max(TOP_K, SEMANTIC_K), similarity=True))
    ids = [s["node"]["id"] for s in reply.get("seeds", [])][:max(TOP_K, SEMANTIC_K)]
    if not ids:
        return [], []
    similarity: dict[str, float] = reply.get("similarity") or {}
    full = client.call("get_context", ContextRequest(node_ids=ids, hops=0, token_budget=32_768))
    by_id = {n["id"]: n for n in full["subgraph"]["nodes"]}
    candidates = [by_id[i] for i in ids if i in by_id]
    seeds = candidates[:TOP_K]
    prompt_seq: list[str] = []
    seen_words: set[str] = set()
    for word in _words(prompt):  # keep order for word pairs, but bound the unique words sent for stemming
        if word not in seen_words and len(seen_words) >= PROMPT_WORDS:
            break
        seen_words.add(word)
        prompt_seq.append(word)
    title_seqs = [_words(_title(n["properties"])) for n in seeds]
    about_words = [set(_words(_about(n["properties"]))) for n in seeds]
    context = context_words(cwd)
    stems = _stems(client, set(prompt_seq).union(*about_words, *map(set, title_seqs), context))
    context_stems = {stems[w] for w in context}
    prompt_stems = {stems[w] for w in prompt_seq} - context_stems
    prompt_pairs = _bigrams([stems[w] for w in prompt_seq], context_stems)
    about_stems = [{stems[w] for w in words} for words in about_words]
    title_pairs = [_bigrams([stems[w] for w in seq], context_stems) for seq in title_seqs]
    lexical: str | None = None
    diagnostics: list[dict] = []
    for i, node in enumerate(candidates):
        entry: dict[str, Any] = {"id": node["id"], "rank": i + 1, "similarity": similarity.get(node["id"])}
        diagnostics.append(entry)
        if i >= len(seeds):
            continue
        others = set().union(*(s for j, s in enumerate(about_stems) if j != i))
        other_pairs = set().union(*(p for j, p in enumerate(title_pairs) if j != i))
        entry["distinct"] = sorted((about_stems[i] - others) & prompt_stems)
        entry["pairs"] = sorted(" ".join(p) for p in (title_pairs[i] - other_pairs) & prompt_pairs)
        if (len(entry["distinct"]) >= MIN_DISTINCT_STEMS or entry["pairs"]) and lexical is None:
            entry["lexical"] = True
            lexical = node["id"]
    picked, gate = decide(lexical, similarity, semantic_thresholds(reply.get("similarity_model")))
    for entry in diagnostics:
        if entry["id"] == picked:
            entry["gate"] = gate
    return [by_id[picked]] if picked else [], diagnostics  # MAX_RECORDS


def _anchors(client: GraphClient, ids: list[str]) -> dict[str, Any]:
    """Stored cited-file anchors per node ID (hidden from ordinary reads)."""
    found: dict[str, Any] = {}
    by_label: dict[str, list[str]] = {}
    for node_id in ids:
        label, key = split_node_id(node_id)
        by_label.setdefault(label, []).append(key)
    for label, keys in by_label.items():
        listed = ", ".join(_literal(k) for k in keys)
        try:
            rows = client.call("cypher_query", QueryRequest(
                cypher=f"MATCH (n:{label}) WHERE n.id IN [{listed}] RETURN n.id, n._source_files", limit=len(keys)))["rows"]
        except Exception:  # noqa: BLE001, S112 - untracked tables have no anchor column
            continue
        found.update((f"{label}:{key}", encoded) for key, encoded in rows)
    return found


def _freshness(encoded: Any, *, live: bool, checked_at: str) -> str:
    try:
        count = len(json.loads(encoded)) if isinstance(encoded, str) else 0
    except ValueError:
        count = 0
    if not count:
        return "Freshness: no cited file is anchored; check sources before relying on details."
    changed = changed_sources(encoded)
    when = "checked now" if live else f"checked {checked_at}; later edits are not reflected"
    state = (f"changed since saved: {', '.join(f'`{c}`' for c in changed)}; recheck before relying on them"
             if changed else f"none of {count} cited files changed since saved")
    return f"Freshness ({when}; only cited files are checked): {state}."


def render_record(node: dict, encoded: Any, *, live: bool, checked_at: str) -> str:
    props = node["properties"]
    head = [f"`{node['id']}`"]
    if props.get("_revision"):
        head.append(f"revision `{props['_revision']}`")
    head.extend(f"{name}: {props[name]}" for name in ("status", "scope") if props.get(name))
    lines = [f"## {_title(props) or node['id']}", " · ".join(head), ""]
    body = _first(props, PROSE_COLUMNS)
    if body:
        lines += [props[body].strip(), ""]
    # Other text fields (a pre-preset record's tradeoff, say) are part of the record too.
    key = str(split_node_id(node["id"])[1])
    shown = {*TITLE_COLUMNS, body, "status", "scope"}
    extra = [f"{name.replace('_', ' ').capitalize()}: {value.strip()}" for name, value in sorted(props.items())
             if name not in shown and not name.startswith("_") and isinstance(value, str) and value.strip()
             and value != key]
    if extra:
        lines += [*extra, ""]
    if props.get("_source"):
        lines.append(f"Source: {props['_source']}")
    lines.append(_freshness(encoded, live=live, checked_at=checked_at))
    return "\n".join(lines) + "\n"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


RECHECK_LIMIT = 20  # records shown earlier in a session whose cited files each prompt rechecks


def _delivery_key(revision: str, changed: list[str]) -> str:
    """What the agent was shown: the record's revision plus which cited files differed then.
    A session dedupes on this, so a source that changes after delivery is noticed."""
    return f"{revision}#{hashlib.sha256(json.dumps(sorted(changed)).encode()).hexdigest()[:12] if changed else ''}"


def _stale_line(node_id: str, changed: list[str]) -> str:
    files = ", ".join(f"`{c}`" for c in changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
    return f"- `{node_id}`: cited {files} changed since it was saved; recheck before relying on it."


def prompt_brief(client: GraphClient, prompt: str, *, cwd: str | None = None,
                 seen: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """Live Markdown for the records a prompt selects, skipping ones already shown as they are.

    `seen` maps node IDs shown earlier in this session to their delivery key (revision and
    cited-file state). A record whose revision is unchanged but whose cited files changed
    since it was shown gets a one-line warning instead of the whole record again, whether
    or not this prompt selects it. Returns the text and the delivery keys to remember.
    """
    chosen, _ = select(client, prompt, cwd=cwd)
    earlier = [i for i in list(seen or {})[-RECHECK_LIMIT:] if i not in {n["id"] for n in chosen}]
    if not chosen and not earlier:
        return "", {}
    anchors = _anchors(client, [n["id"] for n in chosen] + earlier)
    hashed: dict[str, str | None] = {}  # one read per cited file across records in this prompt
    changed = {node_id: changed_sources(anchors.get(node_id), hashed)
               for node_id in [n["id"] for n in chosen] + earlier}
    shown: dict[str, str] = {}
    records: list[dict] = []
    warnings: list[str] = []
    for node in chosen:
        revision = node["properties"].get("_revision") or ""
        key = _delivery_key(revision, changed[node["id"]])
        prior = (seen or {}).get(node["id"])
        if prior == key:
            continue
        if prior is not None and prior.split("#", 1)[0] == revision:
            shown[node["id"]] = key  # same record, sources changed: the agent has the text already
            if changed[node["id"]]:
                warnings.append(_stale_line(node["id"], changed[node["id"]]))
            continue
        records.append(node)
    for node_id in earlier:
        if node_id not in anchors:
            continue  # no anchor column, or the record is gone: nothing to recheck
        prior = (seen or {})[node_id]
        key = _delivery_key(prior.split("#", 1)[0], changed[node_id])
        if key != prior:
            shown[node_id] = key
            if changed[node_id]:
                warnings.append(_stale_line(node_id, changed[node_id]))
    parts: list[str] = []
    if warnings:
        parts.append("Saved project memory shown earlier in this session is out of date (grag); "
                     "checked now, only cited files are checked:\n" + "\n".join(warnings) + "\n")
    checked = _now()
    if records:
        parts.append("Saved project memory matching this request (grag). To correct a record, write it back with its "
                     "revision as the guard, as its own shell command: "
                     "`grag remember \"<text>\" --label <Label> --id <key> --expected-revision <revision>` "
                     "(or upsert_nodes with expected_revision).\n")
    for node in records:
        text = render_record(node, anchors.get(node["id"]), live=True, checked_at=checked)
        if sum(map(len, parts)) + len(text) > HOOK_CHAR_LIMIT:
            break
        parts.append(text)
        shown[node["id"]] = _delivery_key(node["properties"].get("_revision") or "", changed[node["id"]])
    if records and not any(node["id"] in shown for node in records):
        parts.pop()  # no record fit: drop its header
    return ("\n".join(parts) if parts else ""), shown


def _index_items(client: GraphClient) -> list[dict]:
    """The most recently changed memory records. Each memory label is listed on its own, so
    newer nodes in a graph's other tables (concepts, services, ...) never crowd memory out."""
    items: list[dict] = []
    for label in MEMORY_LABELS:
        try:
            listed = client.call("list_memories", MemoryListRequest(label=label, view="recent", limit=INDEX_LIMIT))
        except GragError as exc:
            if "Unknown node label" in str(exc):  # this graph has no such table
                continue
            raise
        items += [i for i in listed["items"] if not i.get("managed")]
    items.sort(key=lambda i: i.get("changed_at") or "", reverse=True)
    return items[:INDEX_LIMIT]


def render_index(items: list[dict], *, link: bool) -> str:
    lines = ["# Saved project memory (grag)", ""]
    for item in items:
        status = f" [{item['status']}]" if item.get("status") else ""
        name = f"[{item['id']}]({_file_name(item['id'])})" if link else f"`{item['id']}`"
        title = item.get("title") or ""
        if (not title or title == item.get("key")) and item.get("preview"):
            title = _headline(item["preview"])  # a title-less record lists its key as title
        lines.append(f"- {name}{status}: {title}")
    if not items:
        lines.append("No saved memory records yet.")
    return "\n".join(lines) + "\n"


CAPTURE = ("Save decisions and reusable findings with `grag remember` before your final answer; "
           "the grag instructions show how.")
EMPTY = f"No saved project memory yet (grag). {CAPTURE}\n"
STARTING = f"Project memory (grag) is starting in the background; matching notes arrive with later prompts. {CAPTURE}\n"


def session_brief(client: GraphClient) -> str:
    items = _index_items(client)
    if not items:
        return EMPTY  # a new project gains nothing until something is saved
    return (render_index(items, link=False)
            + f"\nRelevant records are added to prompts automatically; the full list is in .grag/brief/INDEX.md. {CAPTURE}\n")


def _file_name(node_id: str) -> str:
    label, key = split_node_id(node_id)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-") or "record"
    digest = hashlib.sha256(node_id.encode()).hexdigest()[:8]
    return f"{label}/{safe}-{digest}.md"


POINTER = ("Saved project memory: read .grag/brief/INDEX.md, then the matching record file, "
           "before re-investigating a topic. Each file states when its freshness was checked.")


def sync(client: GraphClient, out: Path) -> dict:
    """Write the static index and one file per current memory record."""
    items = _index_items(client)
    checked = _now()  # get_context applies the current-evidence policy
    records: list[tuple[str, dict]] = []
    ids = [item["id"] for item in items]
    for start in range(0, len(ids), 16):
        reply = client.call("get_context", ContextRequest(node_ids=ids[start:start + 16], hops=0, token_budget=32_768))
        nodes = {n["id"]: n for n in reply["subgraph"]["nodes"]}
        records.extend((node_id, nodes[node_id]) for node_id in ids[start:start + 16] if node_id in nodes)
    anchors = _anchors(client, [node_id for node_id, _ in records])
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for node_id, node in records:
        path = out / _file_name(node_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_record(node, anchors.get(node_id), live=False, checked_at=checked), encoding="utf-8")
        written.append(str(path))
    (out / "INDEX.md").write_text(render_index([i for i in items if i["id"] in dict(records)], link=True),
                                  encoding="utf-8")
    removed = _prune_pages(out, {Path(path) for path in written})
    return {"index": str(out / "INDEX.md"), "records": len(written), "removed": removed,
            "checked_at": checked, "pointer": POINTER}


_PAGE = re.compile(r"^[A-Za-z0-9._-]+-([0-9a-f]{8})\.md$")


def _managed_page(path: Path) -> bool:
    """True only for a page sync wrote: its name's digest matches the record ID on its
    second line, and that ID's label is the folder it sits in. User files never match."""
    match = _PAGE.match(path.name)
    if not match:
        return False
    try:
        with path.open(encoding="utf-8") as handle:
            handle.readline()
            second = handle.readline()
    except (OSError, UnicodeDecodeError):
        return False
    node_id = second.split("`", 2)[1] if second.startswith("`") and second.count("`") >= 2 else ""
    return (bool(node_id) and hashlib.sha256(node_id.encode()).hexdigest()[:8] == match.group(1)
            and node_id.split(":", 1)[0] == path.parent.name)


def _prune_pages(out: Path, keep: set[Path]) -> int:
    """Remove pages of records that left current evidence (retired, superseded, deleted),
    so a stale page is never discoverable beside the index."""
    removed = 0
    for path in out.glob("*/*.md"):
        if path not in keep and _managed_page(path):
            with suppress(OSError):
                path.unlink()
                removed += 1
    return removed


def _session_state(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "grag-brief" / f"{digest}.json"


def _owner_running(config: GragConfig) -> bool:
    """A server already owns the selected graph (or a remote server is configured)."""
    if config.server_url:
        return True
    from grag.admin import find_server

    db = config.db_path.expanduser().resolve()
    return bool(find_server(db) or find_server(db.parent))


def brief_dir(start: Any) -> Path | None:
    """The `.grag/brief` directory of the checkout containing `start`, if push delivery set one up."""
    if not start:
        return None
    path = Path(str(start)).expanduser().resolve()
    for candidate in [path, *path.parents][:12]:
        if (candidate / ".grag" / "brief").is_dir():
            return candidate / ".grag" / "brief"
    return None


def resync(client: GraphClient, start: Any) -> None:
    """Re-render the checkout's brief files, if it has any. Best effort."""
    target = brief_dir(start)
    if target is not None:
        with suppress(Exception):
            sync(client, target)


def _startable(config: GragConfig) -> bool:
    """True when a hook can start this database's owner (a local, existing database)."""
    return not config.server_url and config.db_path is not None and Path(config.db_path).expanduser().exists()


def _start_owner(config: GragConfig, cooldown: float = 60.0) -> None:
    """Launch the graph owner in the background, at most once a minute per database.

    Never waits and never creates a database: a hook must not delay the prompt.
    """
    db = config.db_path.expanduser().resolve()
    if config.server_url or not db.exists():
        return
    marker = Path(tempfile.gettempdir()) / "grag-brief" / f"start-{hashlib.sha256(str(db).encode()).hexdigest()[:16]}"
    with suppress(OSError):
        if time.time() - marker.stat().st_mtime < cooldown:
            return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    import subprocess

    subprocess.Popen(  # noqa: S603 - fixed interpreter and grag's own CLI
        [sys.executable, "-c", "import sys; from grag.cli import main; sys.exit(main(sys.argv[1:]))",
         "--db", str(db), "start"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def hook_claude(raw: str, config: GragConfig, *, timeout: float = 5.0, owner_only: bool = True) -> str:
    """Claude Code SessionStart/UserPromptSubmit adapter. Never raises.

    Owner-only by default: without a running server the hook stays silent instead of
    opening the database itself (slow with local embeddings, and it would write).
    """
    try:
        event = json.loads(raw)
        name = event.get("hook_event_name")
        if name not in ("SessionStart", "UserPromptSubmit"):
            return ""
        if owner_only and not _owner_running(config):
            _start_owner(config)
            if name != "SessionStart" or not _startable(config):
                return ""
            return json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": STARTING}})
        with GraphClient(config, timeout=timeout) as client:
            return claude_event(client, event)
    except Exception:  # noqa: BLE001 - a memory hook must never block the user's prompt
        return ""


def claude_event(client: GraphClient, event: dict) -> str:
    """The Claude Code hook output for one event, given an open client. Raises on errors;
    callers fail open. The owner's /api/brief/hook/claude endpoint runs this in-process."""
    name = event.get("hook_event_name")
    if name == "SessionStart":
        # A new, cleared or compacted context no longer holds earlier injections.
        _session_state(str(event.get("session_id", ""))).unlink(missing_ok=True)
        resync(client, event.get("cwd"))
        text = session_brief(client)
    elif name == "UserPromptSubmit":
        state = _session_state(str(event.get("session_id", "")))
        try:
            seen = json.loads(state.read_text())
        except (OSError, ValueError):
            seen = {}
        text, shown = prompt_brief(client, str(event.get("prompt", "")), cwd=event.get("cwd"), seen=seen)
        if shown:
            state.parent.mkdir(parents=True, exist_ok=True)
            seen.update(shown)
            state.write_text(json.dumps(seen))
    else:
        return ""
    if not text:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}})


CURSOR_RULE = f"""---
description: Saved project memory from grag
alwaysApply: true
---
{POINTER}
"""


def _cursor_state(conversation_id: str) -> Path:
    digest = hashlib.sha256(("cursor:" + conversation_id).encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "grag-brief" / f"{digest}.json"


def _latest_user_query(transcript_path: Any) -> str:
    """The newest user prompt in a Cursor agent transcript (JSONL), or ''."""
    try:
        path = Path(str(transcript_path))
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - 256_000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("role") != "user":
            continue
        content = (entry.get("message") or {}).get("content")
        text = content if isinstance(content, str) else " ".join(
            b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
        return (match.group(1) if match else text).strip()
    return ""


@contextmanager
def _locked(state: Path, wait: float = 3.0) -> Iterator[None]:
    """Serialize hooks that share one state file (Cursor runs tool calls, and their
    hooks, in parallel). An exclusive lock file works on every platform; a stale one
    left by a killed hook expires after ten seconds."""
    lock = state.with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            with suppress(OSError):
                if time.time() - lock.stat().st_mtime > 10:
                    lock.unlink()
                    continue
            if time.monotonic() > deadline:
                raise TimeoutError("hook state is locked") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _cursor_post_tool(event: dict, state: Path, config: GragConfig, *, timeout: float, owner_only: bool) -> str:
    """Deliver the note for this prompt on its first tool call: a note queued by
    beforeSubmitPrompt, or else one selected from the transcript's newest user query."""
    with _locked(state):
        return _cursor_post_tool_locked(event, state, config, timeout=timeout, owner_only=owner_only)


def _cursor_post_tool_locked(event: dict, state: Path, config: GragConfig, *, timeout: float, owner_only: bool) -> str:
    try:
        saved = json.loads(state.read_text())
    except (OSError, ValueError):
        saved = {}
    generation = event.get("generation_id")
    handled = saved.setdefault("handled", [])
    if generation and generation in handled:
        return "{}"
    handled.append(generation)
    del handled[:-50]
    text, shown = "", {}
    pending = saved.get("pending")
    if pending and pending.get("generation_id") in (None, generation):
        del saved["pending"]
        text, shown = pending["text"], pending["shown"]
    else:
        prompt = _latest_user_query(event.get("transcript_path"))
        if prompt and owner_only and not _owner_running(config):
            _start_owner(config)
        elif prompt:
            roots = event.get("workspace_roots") or []
            with GraphClient(config, timeout=timeout) as client:
                text, shown = prompt_brief(client, prompt, cwd=roots[0] if roots else None, seen=saved.get("seen", {}))
    saved.setdefault("seen", {}).update(shown)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(saved))
    return json.dumps({"additional_context": text}) if shown else "{}"


def hook_cursor(raw: str, config: GragConfig, *, timeout: float = 5.0, owner_only: bool = True) -> str:
    """Cursor adapter. Never raises, and never blocks a prompt.

    Cursor cannot add context to a submitted prompt, so the note is delivered after the
    agent's first tool call for that prompt, once (postToolUse). It is queued early by
    beforeSubmitPrompt where that hook fires (always answering continue=true); otherwise
    postToolUse selects it from the transcript's newest user query, as the CLI never fires
    beforeSubmitPrompt. sessionStart injects the index.
    """
    event: dict = {}
    name = None
    try:
        event = json.loads(raw)
        name = event.get("hook_event_name")
        state = _cursor_state(str(event.get("conversation_id") or event.get("session_id") or ""))
        if name == "postToolUse":
            return _cursor_post_tool(event, state, config, timeout=timeout, owner_only=owner_only)
        if name not in ("sessionStart", "beforeSubmitPrompt"):
            return "{}"
        if owner_only and not _owner_running(config):
            _start_owner(config)
            if name == "beforeSubmitPrompt":
                return json.dumps({"continue": True})
            return json.dumps({"additional_context": STARTING}) if _startable(config) else "{}"
        roots = event.get("workspace_roots") or []
        with GraphClient(config, timeout=timeout) as client:
            if name == "sessionStart":
                state.unlink(missing_ok=True)
                resync(client, roots[0] if roots else None)
                text = session_brief(client)
                return json.dumps({"additional_context": text}) if text else "{}"
            try:
                saved = json.loads(state.read_text())
            except (OSError, ValueError):
                saved = {}
            text, shown = prompt_brief(client, str(event.get("prompt", "")), cwd=roots[0] if roots else None,
                                       seen=saved.get("seen", {}))
        if shown:
            with _locked(state):
                try:
                    saved = json.loads(state.read_text())
                except (OSError, ValueError):
                    saved = {}
                saved["pending"] = {"generation_id": event.get("generation_id"), "text": text, "shown": shown}
                state.write_text(json.dumps(saved))
        return json.dumps({"continue": True})
    except Exception:  # noqa: BLE001 - a memory hook must never block the user's prompt
        return json.dumps({"continue": True}) if name == "beforeSubmitPrompt" else "{}"


def brief_command(args: Any, config: GragConfig) -> int:
    if args.brief_cmd == "hook":
        adapter = hook_cursor if args.harness == "cursor" else hook_claude
        sys.stdout.write(adapter(sys.stdin.read(), config))
        return 0
    with GraphClient(config) as client:
        if args.brief_cmd == "sync":
            print(json.dumps(sync(client, Path(args.out)), ensure_ascii=False, indent=2))
        elif args.prompt is None:
            print(render_index(_index_items(client), link=False), end="")
        elif args.explain:
            chosen, diagnostics = select(client, args.prompt, cwd=os.getcwd())
            print(json.dumps({"selected": [n["id"] for n in chosen], "candidates": diagnostics}, indent=2))
        else:
            print(prompt_brief(client, args.prompt, cwd=os.getcwd())[0] or "No saved record matches this prompt.",
                  end="")
    return 0
