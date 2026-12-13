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
from grag.core.errors import GragError, NotFoundError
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
    # One heading line whatever the title holds, so the ID line stays second.
    heading = " ".join((_title(props) or node["id"]).split())
    lines = [f"## {heading}", " · ".join(head), ""]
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
    from grag.retrieval import trace as tracing

    tracing.forget_last()
    chosen, diagnostics = select(client, prompt, cwd=cwd)
    trace_id = tracing.last_trace_id()  # the selection search, when tracing is on

    def outcome(delivered: list[str]) -> None:
        """Record what this prompt injected in full, and which choices were withheld because
        the session already has them, against the selection search's trace."""
        tracing.record_push_outcome(
            delivered=delivered,
            already_delivered=[n["id"] for n in chosen if n["id"] not in delivered and n["id"] in (seen or {})],
            considered=[d["id"] for d in diagnostics], trace_id=trace_id)

    earlier = [i for i in list(seen or {})[-RECHECK_LIMIT:] if i not in {n["id"] for n in chosen}]
    if not chosen and not earlier:
        if trace_id:
            outcome([])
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
    if trace_id:
        outcome([n["id"] for n in records if n["id"] in shown])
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


INVENTORY_PAGE = 100
# A documented bound on one sync's inventory, per memory label. Past it the
# index says so and nothing is pruned on that run (records stay in the graph).
INVENTORY_LIMIT = 10_000
MANIFEST = ".manifest.json"  # pages this directory's syncs wrote, with the content last written
# Committed writes the brief may not reflect yet: one file per mark, never rewritten.
# A sync clears only the marks it saw before it started, so a mark published at any
# later moment survives; no lock is shared with writers. The next hook reconciles.
STALE = ".stale.d"
LEGACY_STALE = ".stale"  # single-file mark written by older grag versions; still honoured
PRESERVED = "_preserved"  # edited generated pages moved aside instead of deleted
_INDEX_NAME = "INDEX.md"


def _inventory(client: GraphClient) -> tuple[list[dict], bool]:
    """Every current memory record, paged, newest change first, and whether the listing is
    known complete. A label's total moving between pages (a concurrent write) restarts
    the listing, up to three times; a failed page raises so a partial read prunes nothing."""
    items: dict[str, dict] = {}
    complete = False
    for _attempt in range(3):
        items, complete, moved = {}, True, False
        for label in MEMORY_LABELS:
            offset, total = 0, None
            while True:
                try:
                    page = client.call("list_memories", MemoryListRequest(
                        label=label, view="recent", offset=offset, limit=INVENTORY_PAGE))
                except GragError as exc:
                    if offset == 0 and "Unknown node label" in str(exc):  # no such table in this graph
                        break
                    raise
                if total is not None and page["total"] != total:
                    moved = True
                    break
                total = page["total"]
                items.update((i["id"], i) for i in page["items"] if not i.get("managed"))
                if page.get("next_offset") is None:
                    break
                offset = page["next_offset"]
                if offset >= INVENTORY_LIMIT:
                    complete = False
                    break
            if moved:
                break
        if not moved:
            break
        complete = False
    ordered = sorted(items.values(), key=lambda i: i.get("changed_at") or "", reverse=True)
    return ordered, complete


def _current_nodes(client: GraphClient, ids: list[str]) -> tuple[dict[str, dict], set[str]]:
    """Nodes of the IDs that are current evidence, and the IDs whose fields still did not
    fit one context reply. A batch that lost a node or a field is refetched one record at
    a time, so a large body never reads as retired or as a shorter record."""
    found: dict[str, dict] = {}
    partial: set[str] = set()

    def fetch(batch: list[str]) -> bool:
        reply = client.call("get_context", ContextRequest(node_ids=batch, hops=0, token_budget=32_768))
        nodes = {n["id"]: n for n in reply["subgraph"]["nodes"]}
        found.update((node_id, nodes[node_id]) for node_id in batch if node_id in nodes)
        return bool(reply.get("truncated") or reply.get("omitted_nodes") or reply.get("omitted_properties"))

    for start in range(0, len(ids), 16):
        batch = ids[start:start + 16]
        if fetch(batch):
            if len(batch) == 1:
                partial.update(node_id for node_id in batch if node_id in found)
                continue
            for node_id in batch:
                found.pop(node_id, None)
        for node_id in [node_id for node_id in batch if node_id not in found]:
            if fetch([node_id]) and node_id in found:
                partial.add(node_id)
    return found, partial


def _not_current(client: GraphClient, ids: list[str]) -> set[str]:
    """IDs confirmed absent from current evidence (retired, superseded, expired or deleted).
    Checked one by one before a page is removed, whatever the inventory said."""
    gone = set()
    for node_id in ids:
        try:
            reply = client.call("get_context", ContextRequest(node_ids=[node_id], hops=0, token_budget=32_768))
        except NotFoundError:
            gone.add(node_id)  # deleted
            continue
        truncated = reply.get("truncated") or reply.get("omitted_nodes")
        if not truncated and not any(n["id"] == node_id for n in reply["subgraph"]["nodes"]):
            gone.add(node_id)
    return gone


def _matches_record(client: GraphClient, node_id: str, text: str) -> bool:
    """A manifest-less page still reads exactly as its (now non-current) record renders,
    freshness line aside: an earlier sync's unedited output, safe to remove."""
    try:
        reply = client.call("get_context", ContextRequest(node_ids=[node_id], hops=0, token_budget=32_768,
                                                          evidence="all"))
    except GragError:
        return False
    node = next((n for n in reply["subgraph"]["nodes"] if n["id"] == node_id), None)
    if node is None or reply.get("omitted_properties"):
        return False
    rendered = render_record(node, None, live=False, checked_at="")
    return _without_freshness(rendered) == _without_freshness(text)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_raw(path: Path) -> bytes | None:
    """A managed page's exact bytes. Only a missing file is absence: any other read
    error propagates, so an unreadable page is never mistaken for one to regenerate."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _decoded(raw: bytes) -> str | None:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


class BriefIncomplete(RuntimeError):
    """Some pages could not be updated or removed. Every other page, the index and the
    manifest were written; the failed pages keep their ownership and the stale mark
    stays, so the next refresh or prompt hook retries them."""

    def __init__(self, failed: dict[str, str]):
        self.failed = dict(failed)
        listed = "; ".join(f"{rel} ({reason})" for rel, reason in sorted(failed.items()))
        super().__init__(f"{len(failed)} brief page(s) not updated, retried on the next refresh: {listed}")


def _load_manifest(out: Path) -> dict[str, dict]:
    try:
        data = json.loads((out / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pages = data.get("pages") if isinstance(data, dict) and data.get("version") == 1 else None
    return {k: v for k, v in pages.items() if isinstance(v, dict)} if isinstance(pages, dict) else {}


def _save_manifest(out: Path, pages: dict[str, dict]) -> None:
    _atomic_write(out / MANIFEST, json.dumps({"version": 1, "pages": pages}, indent=1, sort_keys=True) + "\n")


_REVISION_TOKEN = re.compile(r" · revision `[0-9a-f]+`")


def _without_freshness(text: str) -> str:
    """Generated content minus what changes without an edit: the freshness line and the
    revision token (a retire or supersede changes the revision, not the text)."""
    return "\n".join(_REVISION_TOKEN.sub("", line) for line in text.splitlines() if not line.startswith("Freshness"))


_PAGE = re.compile(r"^[A-Za-z0-9._-]+-([0-9a-f]{8})\.md$")


def _legacy_page_id(path: Path) -> str | None:
    """The record ID of a page an earlier, manifest-less sync wrote, else None.

    Its name's digest must match a backticked record ID on one of its first lines (a
    multi-line title pushed it below line two) and the ID's label must be its folder.
    User files never match."""
    match = _PAGE.match(path.name)
    text = _read(path) if match else None
    if not match or text is None:
        return None
    for line in text.splitlines()[1:6]:
        if line.startswith("`") and line.count("`") >= 2:
            node_id = line.split("`", 2)[1]
            if (hashlib.sha256(node_id.encode()).hexdigest()[:8] == match.group(1)
                    and node_id.split(":", 1)[0] == path.parent.name):
                return node_id
    return None


def _owned_raw(entry: dict | None, raw: bytes | None) -> bool:
    """_owned on exact bytes: bytes that are not UTF-8 are never content a sync wrote."""
    if entry is None or raw is None:
        return False
    digest = hashlib.sha256(raw).hexdigest()
    return digest == entry.get("sha256") or digest == entry.get("previous")


def _owned(entry: dict | None, text: str | None) -> bool:
    """The file still holds content this directory's sync wrote (the last or, after an
    interrupted sync, the previous version)."""
    if entry is None or text is None:
        return False
    digest = _sha(text)
    return digest == entry.get("sha256") or digest == entry.get("previous")


def _preserve(out: Path, rel: str, text: str) -> str:
    """Move an edited generated page aside; returns its new path relative to `out`."""
    target = out / PRESERVED / rel
    if target.exists():
        target = target.with_name(f"{target.stem}-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S%f}.md")
    _atomic_write(target, text)
    return target.relative_to(out).as_posix()


def _preserve_raw(out: Path, rel: str, raw: bytes) -> str:
    """Copy a page's exact bytes aside, verified, before the original is replaced or
    removed; returns the copy's path relative to `out`. A retry of the same failed
    attempt reuses an identical earlier copy instead of making another. Raises OSError
    (the caller then leaves the original untouched) if the copy cannot be made."""
    target = out / PRESERVED / rel
    if target.parent.is_dir():
        for existing in sorted(target.parent.glob(f"{target.stem}*{target.suffix}")):
            with suppress(OSError):
                if existing.read_bytes() == raw:
                    return existing.relative_to(out).as_posix()
    if target.exists():
        target = target.with_name(f"{target.stem}-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S%f}{target.suffix}")
    _atomic_write_bytes(target, raw)
    if target.read_bytes() != raw:
        raise OSError(f"preserved copy {target} does not match the original")
    return target.relative_to(out).as_posix()


def render_full_index(items: list[dict], *, complete: bool, preserved: list[str],
                      failed: dict[str, str] | None = None) -> str:
    text = render_index(items, link=True)
    if not complete:
        text += (f"\nThis list may be incomplete (a label holds more than {INVENTORY_LIMIT} records or "
                 "memory changed during the listing); use `grag search` for older records.\n")
    if preserved:
        text += ("\n## Preserved edits\n\nThese generated pages had local edits when their record changed or "
                 "left current memory, so they were moved here instead of being overwritten or deleted. "
                 "Copy anything you need into a record (`grag remember`), then delete the file.\n\n"
                 + "".join(f"- [{rel}]({rel})\n" for rel in preserved))
    if failed:
        text += ("\n## Not updated\n\nThese pages could not be updated or removed and may be out of date; "
                 "the next refresh retries them.\n\n"
                 + "".join(f"- `{rel}`: {reason}\n" for rel, reason in sorted(failed.items())))
    return text


@contextmanager
def _sync_lock(out: Path, wait: float = 30.0, stale_after: float = 120.0) -> Iterator[None]:
    """One sync per directory at a time; a lock left by a killed process expires."""
    lock = out / ".sync.lock"
    deadline = time.monotonic() + wait
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            with suppress(OSError):
                if time.time() - lock.stat().st_mtime > stale_after:
                    lock.unlink()
                    continue
            if time.monotonic() > deadline:
                raise TimeoutError(f"another brief sync holds {lock}") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def sync(client: GraphClient, out: Path) -> dict:
    """Write INDEX.md and one file per current memory record, and remove pages of records
    that left current evidence.

    Ownership comes from .manifest.json (each page with the content last written), never
    from a page's heading. A generated page with local edits is moved to _preserved/ and
    listed in the index instead of being overwritten or deleted. Pages are removed only
    after their record is confirmed non-current, so a partial or shifting listing never
    deletes a current page. Pages are written atomically; a pending manifest written first
    lets an interrupted sync be recognised and finished by the next one."""
    out.mkdir(parents=True, exist_ok=True)
    with _sync_lock(out):
        return _sync_locked(client, out)


def _sync_locked(client: GraphClient, out: Path) -> dict:
    manifest = _load_manifest(out)
    items, complete = _inventory(client)
    checked = _now()  # get_context applies the current-evidence policy
    nodes, partial = _current_nodes(client, [item["id"] for item in items])
    anchors = _anchors(client, list(nodes))
    rendered = {}
    for node_id, node in nodes.items():
        text = render_record(node, anchors.get(node_id), live=False, checked_at=checked)
        if node_id in partial:
            text += f"Some fields exceed the brief's size budget and are omitted; read `grag inspect {node_id}`.\n"
        rendered[_file_name(node_id)] = (node_id, text)
    preserved_now: list[str] = []
    # Phase 1: record what this sync is about to write, keeping the prior hash, so an
    # interruption leaves every file recognisable.
    pending = dict(manifest)
    for rel, (node_id, text) in rendered.items():
        prior = manifest.get(rel, {}).get("sha256")
        pending[rel] = {"id": node_id, "sha256": _sha(text), "title": text.split("\n", 1)[0].removeprefix("## "),
                        **({"previous": prior} if prior else {})}
    _save_manifest(out, pending)
    # Phase 2: pages, preserving local edits first. A page that cannot be read, saved
    # aside or written is left exactly as it is and keeps its previous ownership.
    failed: dict[str, str] = {}
    retained: dict[str, dict] = {}

    def fail(rel: str, what: str, exc: BaseException) -> None:
        failed[rel] = f"{what}: {type(exc).__name__}"
        if rel in manifest:
            retained[rel] = manifest[rel]

    for rel, (node_id, text) in rendered.items():
        path = out / rel
        data = text.encode("utf-8")
        try:
            raw = _read_raw(path)
        except OSError as exc:
            fail(rel, "unreadable", exc)
            continue
        if raw is not None and raw != data and not _owned_raw(manifest.get(rel), raw):
            existing = _decoded(raw)
            legacy = existing is not None and rel not in manifest and _legacy_page_id(path) == node_id
            if not (legacy and existing is not None and _without_freshness(existing) == _without_freshness(text)):
                try:
                    preserved_now.append(_preserve_raw(out, rel, raw))
                except OSError as exc:
                    fail(rel, "edited page could not be saved aside", exc)
                    continue
        try:
            _atomic_write(path, text)
        except OSError as exc:
            fail(rel, "not written", exc)
    # Phase 3: pages of records that left current memory.
    candidates: dict[str, str | None] = {rel: entry.get("id") for rel, entry in manifest.items() if rel not in rendered}
    for page in out.glob("*/*.md"):
        rel = page.relative_to(out).as_posix()
        if rel not in rendered and rel not in candidates and not rel.startswith(PRESERVED + "/"):
            legacy_id = _legacy_page_id(page)
            if legacy_id:
                candidates[rel] = legacy_id
    gone = _not_current(client, sorted({i for i in candidates.values() if i})) if candidates else set()
    final = {rel: pending[rel] for rel in rendered if rel not in failed}
    removed = 0
    for rel, candidate in candidates.items():
        path = out / rel
        try:
            raw = _read_raw(path)
        except OSError as exc:
            fail(rel, "unreadable", exc)
            continue
        if raw is None:
            continue
        if candidate not in gone:
            if rel in manifest:
                final[rel] = manifest[rel]  # still current (listing missed it): keep the page
            continue
        existing = _decoded(raw)
        if not _owned_raw(manifest.get(rel), raw) and not (
                rel not in manifest and candidate and existing is not None
                and _matches_record(client, candidate, existing)):
            try:
                preserved_now.append(_preserve_raw(out, rel, raw))
            except OSError as exc:
                fail(rel, "edited page could not be saved aside", exc)
                continue
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            fail(rel, "not removed", exc)
            continue
        removed += 1
    listed = [item for item in items if _file_name(item["id"]) in final]
    shown = {_file_name(item["id"]) for item in listed}
    listed += [{"id": entry["id"], "title": entry.get("title", "")} for rel, entry in sorted(final.items())
               if rel not in shown and entry.get("id")]  # current, but missed by this listing
    preserved = sorted(p.relative_to(out).as_posix() for p in (out / PRESERVED).rglob("*.md")) \
        if (out / PRESERVED).is_dir() else []
    _atomic_write(out / _INDEX_NAME, render_full_index(listed, complete=complete, preserved=preserved, failed=failed))
    # Failed pages stay owned (not linked from the index) so a retry can finish them.
    _save_manifest(out, {**final, **retained})
    if failed:
        raise BriefIncomplete(failed)
    return {"index": str(out / _INDEX_NAME), "records": len(rendered), "removed": removed,
            "preserved": preserved_now, "complete": complete, "checked_at": checked, "pointer": POINTER}


def mark_stale(target: Path) -> str:
    """Record that a committed write may not be reflected in `target` yet. Returns the
    mark's token. Each mark is its own file, created exclusively, so concurrent writers in
    any process never overwrite or remove each other's marks, and a writer killed midway
    leaves at worst an empty mark, which the next sync clears."""
    pending = target / STALE
    for _attempt in range(20):
        token = f"{time.time_ns()}-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            pending.mkdir(parents=True, exist_ok=True)
            fd = os.open(pending / token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except (FileNotFoundError, FileExistsError):
            continue  # a cleanup removed the empty folder in between, or a name clash
        try:
            os.write(fd, (dt.datetime.now(dt.UTC).isoformat() + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(pending)
        return token
    raise OSError(f"could not record a pending mark in {pending}")


def _fsync_dir(path: Path) -> None:
    """Best effort: make a new directory entry durable (not supported on Windows)."""
    with suppress(OSError, AttributeError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def stale_tokens(target: Path) -> set[str]:
    """The marks pending now. A legacy single-file mark is first moved, atomically, into the
    mark folder, so an older writer that marks again afterwards creates a new pending mark."""
    pending = target / STALE
    legacy = target / LEGACY_STALE
    if legacy.is_file():
        with suppress(FileNotFoundError):
            pending.mkdir(parents=True, exist_ok=True)
            os.replace(legacy, pending / f"legacy-{time.time_ns()}-{os.getpid()}")
    try:
        return {entry.name for entry in os.scandir(pending) if entry.is_file()}
    except FileNotFoundError:
        return set()


def _clear_marks(target: Path, tokens: set[str]) -> None:
    """Remove exactly the marks a finished sync covered. Marks added since stay. A mark that
    cannot be removed now (a scanner holding it on Windows) only costs one extra sync."""
    pending = target / STALE
    for token in tokens:
        with suppress(OSError):
            (pending / token).unlink(missing_ok=True)
    with suppress(OSError):
        pending.rmdir()  # only when empty; a concurrent writer simply recreates it


def refresh(client: GraphClient, target: Path | None) -> str | None:
    """The shared post-commit refresh: mark the brief stale, re-sync, clear the marks the
    sync covered.

    Returns None on success (or when there is no brief), else a message. A failure never
    means the write rolled back: the write is committed, the mark stays, and the next
    prompt hook (or ``grag brief sync``) reconciles the files. If the mark itself cannot be
    recorded, the sync still runs; only when that fails too does the message say that no
    pending mark exists."""
    if target is None:
        return None
    unmarked: OSError | None = None
    try:
        mark_stale(target)
    except OSError as exc:
        unmarked = exc
    try:
        covered = stale_tokens(target)  # includes this write's mark
        sync(client, target)
        _clear_marks(target, covered)
    except Exception as exc:  # noqa: BLE001 - reported to the caller; the write stands
        if unmarked is not None:
            return (f"{type(exc).__name__}: {exc}; no pending mark could be recorded either "
                    f"({unmarked}), so run 'grag brief sync'")
        return f"{type(exc).__name__}: {exc}"
    return None


def reconcile(client: GraphClient, target: Path | None, *, force: bool = False) -> str | None:
    """Re-sync `target` if a write marked it stale and no sync covering that mark finished
    since, or always with `force` (a write whose mark could not be recorded)."""
    if target is None:
        return None
    try:
        covered = stale_tokens(target)
        if not covered and not force:
            return None
        sync(client, target)
        _clear_marks(target, covered)
    except Exception as exc:  # noqa: BLE001 - hooks fail open
        return f"{type(exc).__name__}: {exc}"
    return None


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


def resync(client: GraphClient, start: Any) -> str | None:
    """Re-render the checkout's brief files, if it has any. Returns an error message
    instead of raising; see refresh()."""
    return refresh(client, brief_dir(start))


def _startable(config: GragConfig) -> bool:
    """True when a hook can start this database's owner (a local, existing database)."""
    return not config.server_url and config.db_path is not None and Path(config.db_path).expanduser().exists()


# Same bootstrap as hook_lite.py: the owner starts from a hook in the user's
# project, so the current directory must not shadow grag's imports.
CLI_BOOTSTRAP = "import sys; sys.path[:] = [p for p in sys.path if p]; from grag.cli import main; sys.exit(main(sys.argv[1:]))"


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
        [sys.executable, "-c", CLI_BOOTSTRAP,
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
    target = brief_dir(event.get("cwd"))
    if client.service is not None and hasattr(client.service, "note_brief_target"):
        client.service.note_brief_target(target)  # the owner refreshes it after later writes
    if name == "SessionStart":
        # A new, cleared or compacted context no longer holds earlier injections.
        _session_state(str(event.get("session_id", ""))).unlink(missing_ok=True)
        refresh(client, target)
        text = session_brief(client)
    elif name == "UserPromptSubmit":
        reconcile(client, target)  # a write whose refresh failed or is still pending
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
            try:
                print(json.dumps(sync(client, Path(args.out)), ensure_ascii=False, indent=2))
            except BriefIncomplete as exc:
                print(f"grag brief sync: {exc}", file=sys.stderr)
                return 1
        elif args.prompt is None:
            print(render_index(_index_items(client), link=False), end="")
        elif args.explain:
            chosen, diagnostics = select(client, args.prompt, cwd=os.getcwd())
            print(json.dumps({"selected": [n["id"] for n in chosen], "candidates": diagnostics}, indent=2))
        else:
            print(prompt_brief(client, args.prompt, cwd=os.getcwd())[0] or "No saved record matches this prompt.",
                  end="")
    return 0
