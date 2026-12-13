"""Push-brief prototype: deterministic memory briefs delivered without tool calls."""
from __future__ import annotations

import json

import pytest

from grag import brief
from grag.client import GraphClient
from grag.config import GragConfig
from grag.core.types import (
    DefineSchemaRequest,
    EvidenceUpdate,
    NodeTableSpec,
    PropertySpec,
    QueryRequest,
    SearchRequest,
    SearchResponse,
    UpsertNode,
    UpsertNodesRequest,
)

RECORDS = {
    "cache-buckets": ("Usage accounting: logical input counts every cache bucket",
                      "How logical input tokens relate to uncached input, cache reads and cache writes.",
                      "Logical input is uncached + cache_read + cache_write; each bucket is kept separately."),
    "retry-budget": ("Router: retry budget for slow upstream calls",
                     "How many times the router retries a slow upstream call and its deadline.",
                     "Two retries within a 30 second deadline; the third failure is returned."),
    "skill-gate": ("Turn completion: explicit outcome when no skill activates",
                   "What a turn reports when the model never selects a skill after bounded retries.",
                   "The turn reports select_skill_required after two nudges."),
}


@pytest.fixture()
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    monkeypatch.setattr(brief.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(brief, "_start_owner", lambda config: None)  # never spawn a real server from tests
    config = GragConfig(db_path=tmp_path / "memory.lbdb", buffer_pool_size=128 * 1024**2)
    cited = {key: tmp_path / f"{key}.py" for key in RECORDS}
    with GraphClient(config) as client:
        client.call("define_schema", DefineSchemaRequest(preset="memory"))
        for key, (title, scope, body) in RECORDS.items():
            cited[key].write_text(f"# {key} v1\n")
            client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
                label="Decision", key=key, properties={"title": title, "scope": scope, "body": body},
                source=f"discussion 2026-09-23; {cited[key]}:1", expected_revision="absent", evidence=EvidenceUpdate())]))
    return config, cited


def _hook(config, prompt, session="s1"):
    raw = brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session,
                                        "prompt": prompt, "cwd": "."}), config, owner_only=False)
    return json.loads(raw)["hookSpecificOutput"]["additionalContext"] if raw else ""


def test_prompt_selects_its_record_and_unrelated_prompts_get_nothing(graph):
    config, _ = graph
    with GraphClient(config) as client:
        chosen, diagnostics = brief.select(client, "How are cache reads and cache writes counted in logical input usage?")
        assert [n["id"] for n in chosen] == ["Decision:cache-buckets"]
        assert diagnostics[0]["distinct"]
        assert brief.select(client, "What's the difference between a list and a tuple in Python?")[0] == []


def test_hook_injects_live_freshness_once_per_revision(graph):
    config, cited = graph
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls."
    text = _hook(config, prompt)
    assert "`Decision:retry-budget` · revision `" in text and "Two retries" in text
    assert "checked now" in text and "none of 1 cited files changed" in text
    assert _hook(config, prompt) == ""  # already shown in this session
    brief.hook_claude(json.dumps({"hook_event_name": "SessionStart", "session_id": "s1", "source": "compact"}), config,
                      owner_only=False)
    assert "Two retries" in _hook(config, prompt)  # compaction dropped the earlier injection
    cited["retry-budget"].write_text("# retry-budget v2\n")
    fresh = _hook(config, prompt, session="s2")
    assert f"changed since saved: `{cited['retry-budget']}`" in fresh
    assert len(fresh) < brief.HOOK_CHAR_LIMIT


def test_session_start_lists_the_index(graph):
    config, _ = graph
    raw = brief.hook_claude(json.dumps({"hook_event_name": "SessionStart", "source": "startup"}), config, owner_only=False)
    text = json.loads(raw)["hookSpecificOutput"]["additionalContext"]
    assert text.count("\n- `Decision:") == 3 and len(text.encode()) < 1500
    assert "grag remember" in text  # every session is reminded how to capture


def test_session_start_breaks_the_cold_start(graph, tmp_path, monkeypatch):
    config, _ = graph
    start = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "c"})
    cursor_start = json.dumps({"hook_event_name": "sessionStart", "conversation_id": "c"})
    # First session: the owner is not up yet, so say it is starting and how to save.
    starting = json.loads(brief.hook_claude(start, config))["hookSpecificOutput"]["additionalContext"]
    assert starting == brief.STARTING and "grag remember" in starting
    assert json.loads(brief.hook_cursor(cursor_start, config))["additional_context"] == brief.STARTING
    # Nothing to start: stay silent rather than promise memory.
    missing = GragConfig(db_path=tmp_path / "absent.lbdb")
    assert brief.hook_claude(start, missing) == "" and brief.hook_cursor(cursor_start, missing) == "{}"
    assert brief.hook_claude(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x", "session_id": "c"}),
                             config) == ""
    # An empty project says so, instead of injecting nothing.
    empty = GragConfig(db_path=tmp_path / "empty.lbdb")
    with GraphClient(empty) as client:
        client.call("define_schema", DefineSchemaRequest(preset="memory"))
    raw = brief.hook_claude(start, empty, owner_only=False)
    assert json.loads(raw)["hookSpecificOutput"]["additionalContext"] == brief.EMPTY


def test_sync_writes_static_files_that_date_their_freshness(graph, tmp_path):
    config, _ = graph
    with GraphClient(config) as client:
        result = brief.sync(client, tmp_path / "brief")
    assert result["records"] == 3 and len(brief.POINTER.encode()) <= 400
    index = (tmp_path / "brief/INDEX.md").read_text()
    link = index.split("](", 2)[1].split(")", 1)[0]
    record = (tmp_path / "brief" / link).read_text()
    assert "later edits are not reflected" in record and "checked now" not in record
    assert "revision `" in record


def test_records_written_before_the_preset_are_listed_selected_and_rendered(tmp_path, monkeypatch):
    # An MCP-era graph keeps decisions as name/rationale/tradeoff; adopting the preset adds empty title/body.
    monkeypatch.setenv("GRAG_EMBED_PROVIDER", "")
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    config = GragConfig(db_path=tmp_path / "legacy.lbdb", buffer_pool_size=128 * 1024**2)
    with GraphClient(config) as client:
        client.call("define_schema", DefineSchemaRequest(node_tables=[NodeTableSpec(
            name="Decision", properties=[PropertySpec(name=p) for p in ("name", "rationale", "tradeoff")])]))
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key="dec-durable-store", properties={
                "name": "Chat transcripts persisted durably in DynamoDB",
                "rationale": "The router writes every answered turn to a DynamoDB transcript table.",
                "tradeoff": "One write per answered turn."})]))
        assert [i["id"] for i in brief._index_items(client)] == ["Decision:dec-durable-store"]  # other labels absent
        client.call("define_schema", DefineSchemaRequest(preset="memory"))
        chosen, _ = brief.select(client, "Are chat transcripts persisted durably in DynamoDB?")
        assert [n["id"] for n in chosen] == ["Decision:dec-durable-store"]
        text = brief.render_record(chosen[0], None, live=True, checked_at="now")
    assert text.startswith("## Chat transcripts persisted durably in DynamoDB\n")
    assert "every answered turn to a DynamoDB" in text and "Tradeoff: One write per answered turn." in text
    assert "Id: " not in text and "Name: " not in text


def test_newer_nodes_in_other_tables_never_crowd_memory_out_of_the_index(graph, monkeypatch):
    config, _ = graph
    monkeypatch.setattr(brief, "INDEX_LIMIT", 3)
    with GraphClient(config) as client:
        client.call("define_schema", DefineSchemaRequest(node_tables=[NodeTableSpec(
            name="Concept", properties=[PropertySpec(name="name")])]))
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Concept", key=f"concept-{i}", properties={"name": f"Concept {i}"}) for i in range(5)]))
        assert sorted(i["id"] for i in brief._index_items(client)) == sorted(f"Decision:{k}" for k in RECORDS)


@pytest.mark.parametrize("raw", ["not json", "{}", json.dumps({"hook_event_name": "Stop"})])
def test_hook_fails_open(graph, raw):
    assert brief.hook_claude(raw, graph[0]) == ""


def test_hook_is_silent_without_a_database(tmp_path, monkeypatch):
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    config = GragConfig(db_path=tmp_path / "missing" / "absent.lbdb")
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "anything", "session_id": "x"})
    assert brief.hook_claude(event, config) == ""
    assert not (tmp_path / "missing").exists()


def test_words_naming_the_checkout_never_select_a_record(graph, tmp_path):
    config, _ = graph
    project = tmp_path / "router-budget"
    (project / ".git").mkdir(parents=True)
    assert {"router", "budget"} <= brief.context_words(str(project / "src"))
    prompt = "Update the router-budget README with local setup steps."
    with GraphClient(config) as client:
        assert [n["id"] for n in brief.select(client, prompt)[0]] == ["Decision:retry-budget"]
        assert brief.select(client, prompt, cwd=str(project))[0] == []


def test_hook_is_owner_only_and_never_opens_the_database(graph):
    config, _ = graph
    files = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in config.db_path.parent.glob(config.db_path.name + "*")}
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "o", "prompt": "router retry budget and deadline"})
    assert brief.hook_claude(event, config) == ""  # no server owns the graph
    assert {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in config.db_path.parent.glob(config.db_path.name + "*")} == files


def test_long_prompts_are_capped_but_still_select(graph):
    config, _ = graph
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls.\n" + "log line 42 ok\n" * 3000
    assert len(prompt) > 40_000
    assert "Two retries" in _hook(config, prompt)


def test_a_request_after_a_pasted_log_still_selects(graph):
    config, _ = graph
    prompt = "log line 42 ok\n" * 3000 + "Given that log, remind me how the router retry budget and deadline work for slow upstream calls."
    assert "Two retries" in _hook(config, prompt)


def _cursor(config, event, **fields):
    raw = brief.hook_cursor(json.dumps({"hook_event_name": event, "conversation_id": "c1", **fields}), config, owner_only=False)
    return json.loads(raw)


def test_cursor_queues_on_submit_and_delivers_once_after_the_first_tool(graph):
    config, _ = graph
    start = _cursor(config, "sessionStart", session_id="c1")
    assert start["additional_context"].count("\n- `Decision:") == 3
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls."
    assert _cursor(config, "beforeSubmitPrompt", generation_id="g1", prompt=prompt) == {"continue": True}
    assert _cursor(config, "postToolUse", generation_id="g0", tool_name="Read") == {}  # a different prompt's tool
    delivered = _cursor(config, "postToolUse", generation_id="g1", tool_name="Read")
    assert "Two retries" in delivered["additional_context"] and "checked now" in delivered["additional_context"]
    assert _cursor(config, "postToolUse", generation_id="g1", tool_name="Grep") == {}  # once per prompt
    assert _cursor(config, "beforeSubmitPrompt", generation_id="g2", prompt=prompt) == {"continue": True}
    assert _cursor(config, "postToolUse", generation_id="g2", tool_name="Read") == {}  # already shown this conversation


@pytest.mark.parametrize("raw", ["not json", json.dumps({"hook_event_name": "beforeSubmitPrompt", "prompt": "x"})])
def test_cursor_never_blocks_a_prompt(tmp_path, monkeypatch, raw):
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    config = GragConfig(db_path=tmp_path / "absent.lbdb")
    out = json.loads(brief.hook_cursor(raw, config))
    assert out in ({"continue": True}, {})
    if "beforeSubmitPrompt" in raw:
        assert out == {"continue": True}
    assert not (tmp_path / "absent.lbdb").exists()


def test_cursor_selects_from_the_transcript_when_submit_hooks_do_not_fire(graph, tmp_path):
    config, _ = graph
    transcript = tmp_path / "t.jsonl"
    query = "Remind me how the router retry budget and deadline work for slow upstream calls."
    transcript.write_text(json.dumps({"role": "user", "message": {"content": [{"type": "text",
                          "text": f"<timestamp>now</timestamp>\n<user_query>\n{query}\n</user_query>"}]}}) + "\n")
    first = _cursor(config, "postToolUse", generation_id="g9", tool_name="Grep", transcript_path=str(transcript))
    assert "Two retries" in first["additional_context"]
    assert _cursor(config, "postToolUse", generation_id="g9", tool_name="Read", transcript_path=str(transcript)) == {}


def test_parallel_tool_hooks_deliver_the_note_once(graph):
    import threading

    config, _ = graph
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls."
    assert _cursor(config, "beforeSubmitPrompt", generation_id="gp", prompt=prompt) == {"continue": True}
    outputs = []
    workers = [threading.Thread(target=lambda: outputs.append(_cursor(config, "postToolUse", generation_id="gp", tool_name="Grep")))
               for _ in range(6)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert sum(bool(o.get("additional_context")) for o in outputs) == 1


def test_owner_launch_is_background_and_rate_limited(tmp_path, monkeypatch):
    import subprocess

    calls = []
    monkeypatch.setattr(brief.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: calls.append((args, kw)))
    brief._start_owner(GragConfig(db_path=tmp_path / "absent.lbdb"))
    assert calls == []  # never creates a database
    db = tmp_path / "memory.lbdb"
    db.write_bytes(b"")
    brief._start_owner(GragConfig(db_path=db))
    brief._start_owner(GragConfig(db_path=db))
    assert len(calls) == 1 and calls[0][0][-3:] == ["--db", str(db.resolve()), "start"] and calls[0][1]["start_new_session"]


def test_session_start_resyncs_the_checkout_briefs(graph, tmp_path):
    config, _ = graph
    project = tmp_path / "repo"
    (project / ".grag" / "brief").mkdir(parents=True)
    brief.hook_claude(json.dumps({"hook_event_name": "SessionStart", "session_id": "r", "cwd": str(project / "src")}),
                      config, owner_only=False)
    assert (project / ".grag/brief/INDEX.md").read_text().count("Decision:") == 3


def test_a_source_change_after_delivery_warns_once_in_the_same_session(graph):
    config, cited = graph
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls."
    assert "Two retries" in _hook(config, prompt)
    assert _hook(config, prompt) == ""  # unchanged: deduplicated
    cited["retry-budget"].write_text("# retry-budget v2\n")
    warning = _hook(config, prompt)
    assert "out of date" in warning and f"`{cited['retry-budget']}`" in warning and "`Decision:retry-budget`" in warning
    assert "Two retries" not in warning and len(warning) < 400  # the agent already holds the text
    assert _hook(config, prompt) == ""  # warned once per freshness state
    # A prompt about something else still carries the warning for a record shown earlier.
    _hook(config, "How are cache reads and cache writes counted in logical input usage?", session="s3")
    cited["cache-buckets"].write_text("# cache-buckets v2\n")
    other = _hook(config, "What's the difference between a list and a tuple in Python?", session="s3")
    assert "`Decision:cache-buckets`" in other and "out of date" in other


def test_old_session_state_keyed_by_revision_alone_still_dedupes(graph, tmp_path):
    config, _ = graph
    prompt = "Remind me how the router retry budget and deadline work for slow upstream calls."
    with GraphClient(config) as client:
        _, shown = brief.prompt_brief(client, prompt)
        revision = shown["Decision:retry-budget"].split("#")[0]
        text, again = brief.prompt_brief(client, prompt, seen={"Decision:retry-budget": revision})
    assert text == "" and again == {"Decision:retry-budget": revision + "#"}


def test_plain_remember_memory_is_listed_and_delivered(graph):
    config, _ = graph
    with GraphClient(config) as client:  # what `grag remember "<text>"` creates without --label
        client.call("define_schema", DefineSchemaRequest(node_tables=[NodeTableSpec(
            name="Memory", primary_key="id", searchable=True, properties=[PropertySpec(name="text")])]))
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Memory", key="5f0c9a1e-0000-4000-8000-000000000001",
            properties={"text": "Staging deploys need the corp-eu VPN profile loaded first. Otherwise the "
                                "registry push times out after ten minutes."}, source="grag remember")]))
    raw = brief.hook_claude(json.dumps({"hook_event_name": "SessionStart", "session_id": "m"}), config, owner_only=False)
    start = json.loads(raw)["hookSpecificOutput"]["additionalContext"]
    assert "Staging deploys need the corp-eu VPN profile loaded first." in start
    assert "5f0c9a1e-0000-4000-8000-000000000001`: 5f0c" not in start  # never the key as its title
    text = _hook(config, "Which VPN profile do staging deploys need?", session="m")
    assert text.startswith("Saved project memory") and "## Staging deploys need the corp-eu VPN profile" in text


@pytest.mark.parametrize(("lexical", "similarity", "expected"), [
    (None, {"A": 0.80, "B": 0.60}, ("A", "semantic")),  # a paraphrase the lexical rules missed
    (None, {"A": 0.80, "B": 0.77}, (None, None)),  # ambiguous: no clear leader
    (None, {"A": 0.62, "B": 0.40}, (None, None)),  # below the floor
    ("B", {"A": 0.80, "B": 0.62}, ("A", "semantic")),  # confident semantics outrank shared words
    ("B", {"A": 0.64, "B": 0.62}, ("B", "lexical")),  # no confident match: the lexical choice stands
    ("B", {"A": 0.58, "B": 0.55}, (None, None)),  # lexical choice the embedding finds unrelated
    ("B", {}, ("B", "lexical")),  # embeddings off or the record not yet embedded
])
def test_semantic_confidence_gate(lexical, similarity, expected):
    thresholds = brief.semantic_thresholds("BAAI/bge-small-en-v1.5")
    assert brief.decide(lexical, similarity, thresholds) == expected
    assert brief.decide(lexical, similarity, brief.semantic_thresholds("some/uncalibrated-model")) == (
        lexical, "lexical" if lexical else None)


def test_similarity_is_only_reported_on_request(graph):
    config, _ = graph
    with GraphClient(config) as client:
        plain = client.call("search_knowledge", SearchRequest(query="router retry budget", top_k=3))
        asked = client.call("search_knowledge", SearchRequest(query="router retry budget", top_k=3, similarity=True))
    assert "similarity" not in plain and "similarity_model" not in plain
    assert "similarity" in SearchResponse.model_fields and asked.get("similarity") == {}  # FTS-only: no cosine


def test_owner_hook_endpoint_matches_the_in_process_hook(graph, monkeypatch):
    from fastapi.testclient import TestClient

    from grag.api.main import create_app
    from grag.config import database_identity

    config, _ = graph
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "api", "cwd": ".",
             "prompt": "Remind me how the router retry budget and deadline work for slow upstream calls."}
    identity = database_identity(config.db_path)
    with TestClient(create_app(config)) as http:
        assert http.post("/api/brief/hook/claude", json=event).status_code == 409  # no identity: not for us
        assert http.post("/api/brief/hook/claude", json=event, headers={"x-grag-server-id": "0" * 64}).status_code == 409
        assert http.post("/api/brief/hook/cursor", json=event, headers={"x-grag-server-id": identity}).status_code == 404
        reply = http.post("/api/brief/hook/claude", json=event, headers={"x-grag-server-id": identity})
        assert reply.status_code == 200
        assert "Two retries" in json.loads(reply.text)["hookSpecificOutput"]["additionalContext"]
        again = http.post("/api/brief/hook/claude", json=event, headers={"x-grag-server-id": identity})
        assert again.status_code == 200 and again.text == ""  # same session state as the CLI hook


def _hook_lite():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("hook_lite", Path(brief.__file__).with_name("hook_lite.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hook_lite_imports_nothing_from_grag_and_falls_back_without_an_owner(tmp_path, monkeypatch):
    import ast
    from pathlib import Path

    source = Path(brief.__file__).with_name("hook_lite.py").read_text()
    imported = {a.name.split(".")[0] for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= set(__import__("sys").stdlib_module_names)
    lite = _hook_lite()
    calls = []
    monkeypatch.setattr(lite, "_fallback", lambda db, harness, raw: calls.append((db, harness, raw)) or 0)
    monkeypatch.setattr(lite.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(lite.sys, "stdin", type("S", (), {"buffer": __import__("io").BytesIO(b'{"x": 1}')})())
    assert lite.main(["--db", str(tmp_path / "m.lbdb"), "claude"]) == 0
    assert calls == [(str(tmp_path / "m.lbdb"), "claude", b'{"x": 1}')]  # no registration: the full hook
    identity = __import__("hashlib").sha256(str((tmp_path / "m.lbdb").resolve()).encode()).hexdigest()
    (tmp_path / ".grag" / "run").mkdir(parents=True)
    (tmp_path / ".grag" / "run" / f"{identity[:8]}.json").write_text(json.dumps({"host": "127.0.0.1", "port": 9}))
    monkeypatch.setattr(lite.sys, "stdin", type("S", (), {"buffer": __import__("io").BytesIO(b"{}")})())
    assert lite.main(["--db", str(tmp_path / "m.lbdb"), "claude"]) == 0 and len(calls) == 2  # owner gone: the full hook


def test_resync_removes_pages_of_retired_records_but_keeps_user_files(graph, tmp_path):
    config, _ = graph
    out = tmp_path / "brief"
    (out / "Decision").mkdir(parents=True)
    mine = out / "Decision" / "my-notes-0123abcd.md"
    mine.write_text("# mine\n`Decision:other` hand-written\n")
    with GraphClient(config) as client:
        brief.sync(client, out)
        pages = sorted(p.name for p in (out / "Decision").glob("retry-budget-*.md"))
        assert len(pages) == 1
        revision = client.call("cypher_query", QueryRequest(
            cypher="MATCH (n:Decision) WHERE n.id = 'retry-budget' RETURN n"))["rows"][0][0]["_revision"]
        client.call("upsert_nodes", UpsertNodesRequest(nodes=[UpsertNode(
            label="Decision", key="retry-budget", expected_revision=revision,
            evidence=EvidenceUpdate(state="retracted"))]))
        result = brief.sync(client, out)
    assert result["removed"] == 1 and not list((out / "Decision").glob("retry-budget-*.md"))
    assert mine.read_text().startswith("# mine")
