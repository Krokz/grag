"""Project initialisation — register grag with LLM clients and update CLAUDE.md.

Supported clients and their MCP config locations:
    claude   — project-root/.mcp.json        (Claude Code, project-scoped)
    cursor   — project-root/.cursor/mcp.json
    windsurf — ~/.codeium/windsurf/mcp_config.json
    zed      — ~/.config/zed/settings.json   (JSONC; comments preserved)

Skill-capable harnesses also get the packaged grag SKILL.md (the operating
guidance that makes the MCP tools effective):
    claude   — project-root/.claude/skills/grag/SKILL.md
    cursor   — project-root/.cursor/skills/grag/SKILL.md
    windsurf — project-root/.windsurf/skills/grag/SKILL.md
    zed      — project-root/.agents/skills/grag/SKILL.md
    codex    — project-root/.agents/skills/grag/SKILL.md  (detected, no MCP config)

Global skill installation uses the corresponding home directory; Windsurf's
user-level skill location is ~/.codeium/windsurf/skills. Claude's personal skills
follow CLAUDE_CONFIG_DIR when set.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from grag.config_document import edit_server
from grag.project_files import (
    DeleteOp,
    ProjectConfigError,
    SkipOp,
    WriteOp,
    snapshot,
)
from grag.project_files import apply_ops as apply_ops
from grag.project_files import preview_ops as preview_ops

# Idempotency markers so we can detect and replace an existing block.
_BLOCK_START = "<!-- grag:start -->"
_BLOCK_END = "<!-- grag:end -->"

_CLIENTS: tuple[str, ...] = ("claude", "cursor", "windsurf", "zed")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _grag_bin() -> str:
    """Command the MCP client should spawn for grag.

    A globally installed grag (pipx / uv tool / homebrew — anything outside the
    running interpreter's prefix) is written as bare ``"grag"``: it stays valid
    when the install is upgraded or moved. A grag inside the current virtualenv
    keeps its absolute path — the client's PATH won't have the venv on it —
    at the cost of breaking if the venv is recreated (re-run ``grag init``).
    """
    import shutil

    found = shutil.which("grag")
    if found:
        if not Path(found).resolve().is_relative_to(Path(sys.prefix).resolve()):
            return "grag"
        return found
    # grag is running right now; sys.argv[0] is definitionally correct.
    return sys.argv[0]


def _fastembed_available() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("fastembed") is not None
    except (ImportError, ValueError):
        return False


def _config_op(path: Path, section: str, entry: dict | None) -> WriteOp | None:
    before = snapshot(path)
    if before.data is None:
        if entry is None:
            return None
        content = (
            json.dumps({section: {"grag": entry}}, indent=2, ensure_ascii=False) + "\n"
        )
    else:
        try:
            content = edit_server(
                before.text, section, entry, jsonc=section == "context_servers"
            )
        except (ValueError, RecursionError) as exc:
            detail = (
                f"line {exc.lineno}, column {exc.colno}: {exc.msg}"
                if isinstance(exc, json.JSONDecodeError)
                else "configuration is nested too deeply"
                if isinstance(exc, RecursionError)
                else str(exc)
            )
            raise ProjectConfigError(
                f"{path}: {detail}; left intact. Fix the file and retry init"
            ) from exc
        if entry is None and content == before.text:
            return None
    return WriteOp(path, content, before)


def _set_config(path: Path, section: str, entry: dict) -> WriteOp:
    op = _config_op(path, section, entry)
    if op is None:
        raise ProjectConfigError(f"{path}: could not plan registration")
    return op


def _stdio_entry(db_path: Path, port: int = 8471, *, auto_embed: bool = True) -> dict:
    """Stdio entry with --auto-serve: starts grag serve --with-mcp if needed, then proxies.

    The proxy process holds no write lock, so the browser UI and LLM tools work
    simultaneously. When fastembed is installed, GRAG_EMBED_PROVIDER is baked
    into the entry so the auto-served daemon inherits it — otherwise a user who
    installed the embed-local extra would silently get FTS-only retrieval.
    """
    entry: dict = {
        "command": _grag_bin(),
        "args": [
            "--db",
            str(db_path.resolve()),
            "mcp",
            "--auto-serve",
            "--port",
            str(port),
        ],
    }
    if auto_embed and _fastembed_available():
        entry["env"] = {"GRAG_EMBED_PROVIDER": "fastembed"}
    return entry


def _url_entry(port: int) -> dict:
    return {"url": f"http://127.0.0.1:{port}/mcp/"}


# The token is referenced, never stored: MCP configs live in the repo, and
# Claude Code / Cursor expand ${VAR} from the client's environment at spawn.
_TOKEN_REF = "${GRAG_API_TOKEN}"  # noqa: S105 — a reference, not a secret


def _remote_stdio_entry(server_url: str, server_db: str | None = None) -> dict:
    """Stdio entry that proxies to a remote grag server (no local database).

    ``grag mcp --server-url`` never opens a .lbdb and never spawns a daemon;
    it reconnects when the remote restarts. The bearer token comes from the
    client's environment via ``${GRAG_API_TOKEN}``.
    """
    args = ["mcp", "--server-url", server_url]
    if server_db:
        args += ["--server-db", server_db]
    return {
        "command": _grag_bin(),
        "args": args,
        "env": {"GRAG_API_TOKEN": _TOKEN_REF},
    }


def _remote_url_entry(server_url: str, server_db: str | None = None) -> dict:
    """Direct streamable-http entry for clients that speak HTTP MCP natively."""
    headers = {"Authorization": f"Bearer {_TOKEN_REF}"}
    if server_db:
        headers["x-grag-db"] = server_db
    return {"type": "http", "url": f"{server_url}/mcp/", "headers": headers}


def _mcp_entry(
    db_path: Path,
    stdio: bool,
    port: int,
    server_url: str | None,
    server_db: str | None,
    auto_embed: bool = True,
) -> dict:
    if server_url:
        return (
            _remote_stdio_entry(server_url, server_db)
            if stdio
            else _remote_url_entry(server_url, server_db)
        )
    if stdio:
        return _stdio_entry(db_path, port, auto_embed=auto_embed)
    from grag.admin import _http_origin, find_server

    entry = _url_entry(port)
    owner = find_server(db_path)
    if owner and owner.port == port and owner.mcp_enabled and owner.mcp_path:
        origin = _http_origin(owner.host, owner.port)
        if origin:
            entry = {"url": f"{origin}{owner.mcp_path.rstrip('/')}/"}
    if os.environ.get("GRAG_API_TOKEN"):
        entry["headers"] = {"Authorization": f"Bearer {_TOKEN_REF}"}
    return entry


# ---------------------------------------------------------------------------
# per-client MCP config
# ---------------------------------------------------------------------------


def _op_claude(
    project_root: Path,
    db_path: Path,
    stdio: bool,
    port: int,
    server_url: str | None = None,
    server_db: str | None = None,
    auto_embed: bool = True,
) -> WriteOp:
    path = project_root / ".mcp.json"
    return _set_config(
        path, "mcpServers", _mcp_entry(db_path, stdio, port, server_url, server_db, auto_embed)
    )


def _op_cursor(
    project_root: Path,
    db_path: Path,
    stdio: bool,
    port: int,
    server_url: str | None = None,
    server_db: str | None = None,
    auto_embed: bool = True,
) -> WriteOp:
    path = project_root / ".cursor" / "mcp.json"
    return _set_config(
        path, "mcpServers", _mcp_entry(db_path, stdio, port, server_url, server_db, auto_embed)
    )


def _op_windsurf(
    db_path: Path,
    stdio: bool,
    port: int,
    server_url: str | None = None,
    server_db: str | None = None,
    auto_embed: bool = True,
) -> WriteOp:
    path = Path.home() / ".codeium" / "windsurf" / "mcp_config.json"
    return _set_config(
        path, "mcpServers", _mcp_entry(db_path, stdio, port, server_url, server_db, auto_embed)
    )


def _op_zed(
    db_path: Path,
    port: int = 8471,
    server_url: str | None = None,
    server_db: str | None = None,
    auto_embed: bool = True,
) -> WriteOp:
    """Zed registrations use stdio; preserve existing JSONC comments/settings."""
    path = Path.home() / ".config" / "zed" / "settings.json"
    entry = _mcp_entry(db_path, True, port, server_url, server_db, auto_embed)
    return _set_config(path, "context_servers", _zed_command(entry))


def _zed_command(entry: dict) -> dict:
    command = {"path": entry["command"], "args": entry["args"]}
    if "env" in entry:
        command["env"] = entry["env"]
    return {"command": command}


# ---------------------------------------------------------------------------
# client detection + plan_mcp_ops
# ---------------------------------------------------------------------------


def _claude_config_dir() -> Path:
    """Match Claude's profile override for personal skill discovery."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def detect_clients(project_root: Path, *, fallback: bool = True) -> list[str]:
    """Return the names of LLM clients whose config dirs are present.

    Falls back to ['claude'] (writes .mcp.json) when nothing is detected —
    .mcp.json is the most widely understood format and is harmless to create.
    """
    found: list[str] = []
    if (project_root / ".claude").is_dir() or _claude_config_dir().is_dir():
        found.append("claude")
    if (project_root / ".cursor").is_dir() or (Path.home() / ".cursor").is_dir():
        found.append("cursor")
    if (project_root / ".windsurf").is_dir() or (Path.home() / ".codeium" / "windsurf").is_dir():
        found.append("windsurf")
    if (Path.home() / ".config" / "zed").is_dir():
        found.append("zed")
    return found or (["claude"] if fallback else [])


def plan_mcp_ops(
    clients: list[str],
    project_root: Path,
    db_path: Path,
    *,
    stdio: bool = True,
    port: int = 8471,
    server_url: str | None = None,
    server_db: str | None = None,
    auto_embed: bool = True,
) -> list[WriteOp | SkipOp]:
    """Plan MCP config write-ops.

    Default transport is stdio with ``--auto-serve``: the client starts
    ``grag mcp --auto-serve`` which auto-starts ``grag serve --with-mcp``
    as a background daemon if it is not running, then proxies the stdio
    connection to it.  The proxy holds no write lock, so the browser UI and
    LLM tools work simultaneously.

    Pass ``stdio=False`` for explicit URL transport: writes ``{"url": "http://..."}``
    and requires the user to start ``grag serve --with-mcp`` manually before
    connecting.

    Pass ``server_url`` to target a remote grag server instead of a local
    database: stdio writes ``grag mcp --server-url`` (self-healing proxy),
    URL transport writes the server's ``/mcp/`` endpoint with a bearer
    header. Both reference ``${GRAG_API_TOKEN}`` rather than storing it.
    """
    ops: list[WriteOp | SkipOp] = []
    for client in clients:
        if client == "claude":
            ops.append(
                _op_claude(project_root, db_path, stdio, port, server_url, server_db, auto_embed)
            )
        elif client == "cursor":
            ops.append(
                _op_cursor(project_root, db_path, stdio, port, server_url, server_db, auto_embed)
            )
        elif client == "windsurf":
            ops.append(_op_windsurf(db_path, stdio, port, server_url, server_db, auto_embed))
        elif client == "zed":
            # Zed context_servers are stdio-only
            ops.append(_op_zed(db_path, port, server_url, server_db, auto_embed))
    return ops


# ---------------------------------------------------------------------------
# SKILL.md scaffolding
# ---------------------------------------------------------------------------

# Harnesses that read a project-level SKILL.md, keyed by init client.
_SKILL_DIRS = {
    "claude": ".claude", "cursor": ".cursor", "windsurf": ".windsurf",
    "zed": ".agents", "codex": ".agents",
}


def _skill_template() -> str:
    """The canonical grag SKILL.md shipped inside the wheel."""
    from importlib.resources import files

    return files("grag.assets").joinpath("skill/SKILL.md").read_text(encoding="utf-8")


def _skill_references() -> dict[str, str]:
    """Ship conditional guidance with the entrypoint, including in wheel installs."""
    from importlib.resources import files

    root = files("grag.assets").joinpath("skill/references")
    return {item.name: item.read_text(encoding="utf-8")
            for item in sorted(root.iterdir(), key=lambda item: item.name)
            if item.is_file() and item.name.endswith(".md")}


def _reference_ops(directory: Path, references: dict[str, str], *, remove: bool = False) -> list[WriteOp | DeleteOp | SkipOp]:
    ops: list[WriteOp | DeleteOp | SkipOp] = []
    for name, template in references.items():
        path = directory / "references" / name
        before = snapshot(path)
        if before.data is None:
            if not remove:
                ops.append(WriteOp(path, template, before))
            continue
        current = before.text
        equal = current.replace("\r\n", "\n") == template
        if remove:
            ops.append(DeleteOp(path, before) if equal else SkipOp(path, "Skill reference was modified — retained"))
        elif not equal:
            if not current.startswith("<!-- grag-managed skill reference:"):
                raise ProjectConfigError(f"Skill reference {path} is user content; move it before installing grag's reference bundle")
            newline = "\r\n" if "\r\n" in current else "\n"
            ops.append(WriteOp(path, template.replace("\n", newline), before))
    return ops


def _skill_paths(clients: list[str], project_root: Path) -> list[Path]:
    """Project-level SKILL.md targets for every harness the user evidently uses.

    A skill file is inert unless its harness reads it, so scaffold beyond the
    --client list: any harness with a project-level or user-level config dir
    gets one. Codex (``.agents/skills/``) has no MCP config in ``grag init``
    but reads the same skill format.
    """
    dirs = [_SKILL_DIRS[c] for c in clients if c in _SKILL_DIRS]
    dirs.extend(_SKILL_DIRS[c] for c in detect_clients(project_root, fallback=False))
    if (project_root / ".agents").is_dir() or (Path.home() / ".codex").is_dir():
        dirs.append(".agents")
    return [
        project_root / d / "skills" / "grag" / "SKILL.md" for d in dict.fromkeys(dirs)
    ]


def _is_grag_skill(text: str) -> bool:
    """Whether an existing SKILL.md is grag's own (frontmatter ``name: grag``)."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.DOTALL)
    if not m:
        return False
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "name":
            return value.strip() == "grag"
    return False


def plan_skill_ops(clients: list[str], project_root: Path) -> list[WriteOp | DeleteOp | SkipOp]:
    """Plan SKILL.md writes so agents get grag's operating guidance, not just tools.

    An existing file is only replaced when it is grag's own skill (an older
    template or a user-edited grag skill — frontmatter ``name: grag``). Any
    other SKILL.md is user content: the template is appended, never clobbered.
    """
    return _plan_skill_writes(_skill_paths(clients, project_root))


def _plan_skill_writes(paths: list[Path]) -> list[WriteOp | DeleteOp | SkipOp]:
    template = _skill_template()
    references = _skill_references()
    ops: list[WriteOp | DeleteOp | SkipOp] = []
    for path in paths:
        # References precede the entrypoint so a fresh install doesn't advertise
        # files that have not been written yet. All operations use checked writes.
        ops.extend(_reference_ops(path.parent, references))
        before = snapshot(path)
        if before.data is None:
            ops.append(WriteOp(path, template, before))
            continue
        current = before.text
        newline = "\r\n" if "\r\n" in current else "\n"
        replacement = template.replace("\n", newline)
        if (
            current in (template, replacement)
            or current.endswith("\n\n" + template)
            or current.endswith("\r\n\r\n" + template.replace("\n", "\r\n"))
        ):
            continue  # already current — nothing to do
        if _is_grag_skill(current):
            ops.append(WriteOp(path, replacement, before))
        else:
            ops.append(WriteOp(path, current.rstrip("\r\n") + newline * 2 + replacement, before))
    return ops


def plan_skill_removal_ops(
    clients: list[str], project_root: Path
) -> list[DeleteOp | SkipOp | WriteOp]:
    """Plan SKILL.md removals.

    A file holding only the template is deleted; a file the template was
    appended to is restored to its pre-init content; anything else was
    modified by the user and is skipped with a manual-removal note.
    """
    return _plan_skill_removals(_skill_paths(clients, project_root))


def _plan_skill_removals(paths: list[Path]) -> list[DeleteOp | SkipOp | WriteOp]:
    template = _skill_template()
    references = _skill_references()
    ops: list[DeleteOp | SkipOp | WriteOp] = []
    for path in paths:
        before = snapshot(path)
        if before.data is None:
            ops.extend(_reference_ops(path.parent, references, remove=True))
            continue
        current = before.text
        candidates = (template, template.replace("\n", "\r\n"))
        matched = next((value for value in candidates if current.endswith(value)), None)
        if current in candidates:
            ops.append(DeleteOp(path, before))
        elif matched is not None:
            prefix = current[: -len(matched)].rstrip("\r\n")
            newline = "\r\n" if "\r\n" in prefix else "\n"
            ops.append(WriteOp(path, prefix + newline, before))
        else:
            ops.append(
                SkipOp(path, "SKILL.md was modified after init — remove it manually")
            )
            continue  # a retained custom entrypoint may still need its references
        ops.extend(_reference_ops(path.parent, references, remove=True))
    return ops


def plan_global_skill_ops(client: str = "auto", *, remove: bool = False) -> list[WriteOp | DeleteOp | SkipOp]:
    """Install the portable bundle without any project/database registration."""
    home = Path.home()
    if client == "auto":
        clients = detect_clients(home, fallback=False)
        if (home / ".codex").is_dir() or (home / ".agents").is_dir():
            clients.append("codex")
        clients = clients or ["claude"]
    else:
        clients = [client]
    directories = {**_SKILL_DIRS, "windsurf": ".codeium/windsurf"}
    paths = list(dict.fromkeys(
        (_claude_config_dir() if c == "claude" else home / directories[c]) / "skills/grag/SKILL.md"
        for c in clients
    ))
    return _plan_skill_removals(paths) if remove else _plan_skill_writes(paths)


# ---------------------------------------------------------------------------
# CLAUDE.md block
# ---------------------------------------------------------------------------

_MCP_GUIDANCE = (
    "Use the registered grag MCP tools for graph reads, writes and ingestion (discover "
    "deferred tools first). Fall back to the CLI only for setup, an explicit request or a "
    "failed connection, and say why; empty results and validation errors are not "
    "connection failures.\n\n"
)

# Condensed on purpose: Claude Code also receives the MCP server instructions, so the
# full rules live there and in the skill; this block keeps the triggers for any client.
_LOOKUP_GUIDANCE = (
    "Use source search for code navigation and grag for saved decisions, findings and "
    "relationships; focused `search_knowledge` needs no schema preflight.\n\n"
    "Capture step: when the user states a decision or you establish a reusable finding, save "
    "it before the final answer unless the request is read-only. One `search_knowledge` with "
    "the memory labels (an explicit zero in `label_hits` means none matched), then a guarded "
    "`upsert_nodes`: a found record's `_revision` as `expected_revision`, or `\"absent\"` to "
    "create. The MCP server instructions and the grag skill's memory reference give the full "
    "rules.  \n"
)


def _claude_md_block(
    db_path: Path,
    port: int = 8471,
    server_url: str | None = None,
    server_db: str | None = None,
) -> str:
    if server_url:
        where = f"`{server_url}`" + (f" (database `{server_db}`)" if server_db else "")
        return (
            f"{_BLOCK_START}\n"
            "## grag\n\n"
            f"Shared knowledge graph served remotely at {where}.  \n"
            "Connect: `grag mcp --server-url "
            f"{server_url}` with `GRAG_API_TOKEN` exported; the graph is shared "
            "with the whole team, so writes land for everyone.\n\n"
            f"{_MCP_GUIDANCE}"
            f"{_LOOKUP_GUIDANCE}"
            "Code is indexed on the server (do not `ingest_code` local paths). "
            "New facts: `upsert_nodes` / `upsert_edges`.\n"
            f"{_BLOCK_END}"
        )
    db = db_path.resolve()
    return (
        f"{_BLOCK_START}\n"
        "## grag\n\n"
        f"Database: `{db}`  \n"
        "Use the registered MCP connection to the shared database owner. "
        "BM25 works without an embedding model.\n\n"
        f"{_MCP_GUIDANCE}"
        f"{_LOOKUP_GUIDANCE}"
        "Index missing code scope with `ingest_code`. Save sourced facts with "
        "`upsert_nodes` / `upsert_edges`. See the grag skill for detailed workflows.\n"
        f"{_BLOCK_END}"
    )


def plan_claude_md_op(
    project_root: Path,
    db_path: Path,
    port: int = 8471,
    server_url: str | None = None,
    server_db: str | None = None,
) -> WriteOp:
    """Build a write-op that inserts or replaces the grag block in CLAUDE.md."""
    path = claude_md_path(project_root)
    before = snapshot(path)
    block = _claude_md_block(db_path, port, server_url, server_db)
    if before.data is not None:
        text = before.text
        span = _block_span(path, text)
        newline = "\r\n" if "\r\n" in text else "\n"
        block = block.replace("\n", newline)
        if span is not None:
            start, end = span
            new_text = text[:start] + block + text[end:]
        else:
            sep = newline if text.endswith("\n") else newline * 2
            new_text = text + sep + block + newline
        return WriteOp(path, new_text, before)
    return WriteOp(path, block + "\n", before)


def claude_md_path(project_root: Path) -> Path:
    """The file init edits for the project's CLAUDE.md.

    A symlink to a Markdown file inside the project (CLAUDE.md -> AGENTS.md, so every
    harness reads one file) is followed; any other link is returned as is, and
    snapshot() refuses it, so a block is never appended to code or git internals.
    """
    path = project_root / "CLAUDE.md"
    if not path.is_symlink():
        return path
    root, target = project_root.resolve(), path.resolve()
    inside = target.is_relative_to(root) and ".git" not in target.relative_to(root).parts
    return target if inside and target.suffix.casefold() == ".md" and target.is_file() else path


def _block_span(path: Path, text: str) -> tuple[int, int] | None:
    starts, ends = text.count(_BLOCK_START), text.count(_BLOCK_END)
    if starts == ends == 0:
        return None
    start, end = text.find(_BLOCK_START), text.find(_BLOCK_END)
    if starts != 1 or ends != 1 or start >= end:
        raise ProjectConfigError(
            f"{path}: ambiguous grag block markers; repair the markers and retry init"
        )
    return start, end + len(_BLOCK_END)


# ---------------------------------------------------------------------------
# push delivery (grag init --delivery push)
# ---------------------------------------------------------------------------

_HOOK_MARKER = {"claude": "brief hook claude", "cursor": "brief hook cursor"}
_CLAUDE_EVENTS = {"SessionStart": "startup|resume|clear|compact", "UserPromptSubmit": None}
_CURSOR_EVENTS = ("sessionStart", "beforeSubmitPrompt", "postToolUse")
_RULE_MARKER = "<!-- grag-managed rule: memory -->"


def _hook_command(db_path: Path, harness: str) -> str:
    import shlex

    return f"{shlex.quote(_grag_bin())} --db {shlex.quote(str(db_path.resolve()))} brief hook {harness}"


def _mentions(value: object, marker: str) -> bool:
    return isinstance(value, dict) and marker in str(value.get("command", ""))


def _hooks_op(path: Path, harness: str, db_path: Path | None) -> WriteOp | None:
    """Add (db_path given) or remove (None) grag's hook entries, keeping every other hook."""
    marker = _HOOK_MARKER[harness]
    before = snapshot(path)
    try:
        data = json.loads(before.text) if before.data is not None and before.text.strip() else {}
    except json.JSONDecodeError as exc:
        raise ProjectConfigError(f"{path}: line {exc.lineno}, column {exc.colno}: {exc.msg}; left intact") from exc
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ProjectConfigError(f"{path}: expected a JSON object with a 'hooks' object; left intact")
    hooks = data.setdefault("hooks", {})
    for event in list(hooks):
        groups = hooks[event] if isinstance(hooks[event], list) else []
        kept = []
        for group in groups:
            if harness == "claude" and isinstance(group, dict) and isinstance(group.get("hooks"), list):
                inner = [h for h in group["hooks"] if not _mentions(h, marker)]
                if inner:
                    kept.append({**group, "hooks": inner})
            elif not _mentions(group, marker):
                kept.append(group)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if db_path is not None:
        command = _hook_command(db_path, harness)
        if harness == "claude":
            for event, matcher in _CLAUDE_EVENTS.items():
                entry: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
                if matcher:
                    entry = {"matcher": matcher, **entry}
                hooks.setdefault(event, []).append(entry)
        else:
            data.setdefault("version", 1)
            for event in _CURSOR_EVENTS:
                hooks.setdefault(event, []).append({"command": command, "timeout": 30})
    if not hooks:
        del data["hooks"]
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if before.data is None and db_path is None:
        return None
    if before.data is not None and content == before.text:
        return None
    return WriteOp(path, content, before)


# How push-delivery agents write and read memory; shared by the CLAUDE.md block and the Cursor rule.
_PUSH_WRITE_GUIDE = (
    "Capture step: when the user states a decision or you establish a reusable finding, save it before "
    "your final answer unless the request is read-only. Check `.grag/brief/INDEX.md` first and correct "
    "a matching record instead of adding a second one.\n\n"
    "Save a decision, finding, task or open question a later session should know, with its "
    "reason, scope, source and limits:  \n"
    '`grag remember "<body>" --label Decision|Insight|Task|Question --id <slug> --title "<title>" '
    '--scope "<scope>" --source "<discussion or file:line from the checkout root>" --track-history`  \n'
    "Correct one with its key and revision (omit the text to change only `--status`):  \n"
    '`grag remember "<body>" --label <Label> --id <key> --expected-revision <revision> --reason "<why>"`  \n'
    "Read one with its correction history and the version the last correction replaced:  \n"
    "`grag inspect <Label:key> --history`\n\n"
    "Run each `grag` command as its own shell command, not joined with `;`, `&&`, a pipe or a "
    "function definition, so permission rules recognize it.\n"
)


def _cursor_rule() -> str:
    from grag.brief import POINTER

    return (f"---\ndescription: Saved project memory from grag\nalwaysApply: true\n---\n{_RULE_MARKER}\n{POINTER}\n\n"
            f"{_PUSH_WRITE_GUIDE}")


def _rule_op(project_root: Path, *, remove: bool = False) -> WriteOp | DeleteOp | SkipOp | None:
    path = project_root / ".cursor" / "rules" / "grag-memory.mdc"
    before = snapshot(path)
    if before.data is not None and _RULE_MARKER not in before.text:
        return SkipOp(path, "user content; not a grag-managed rule")
    if remove:
        return DeleteOp(path, before) if before.data is not None else None
    content = _cursor_rule()
    return None if before.text == content else WriteOp(path, content, before)


def _push_md_block(db_path: Path) -> str:
    return (
        f"{_BLOCK_START}\n"
        "## grag (push delivery)\n\n"
        "Saved project memory that matches a request is added to your context automatically, "
        "with a freshness line: recheck any file it says changed before relying on the note. "
        "The full list is `.grag/brief/INDEX.md`.\n\n"
        f"{_PUSH_WRITE_GUIDE}\n"
        f"Database: `{db_path.resolve()}`\n"
        f"{_BLOCK_END}"
    )


def parent_grag_sections(project_root: Path) -> list[tuple[Path, str | None]]:
    """CLAUDE.md files above the project with their own grag section, and the database each
    names. Claude Code loads parent CLAUDE.md files, so their grag instructions apply here too."""
    found = []
    for directory in project_root.resolve().parents:
        path = directory / "CLAUDE.md"
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _BLOCK_START in text:
            database = re.search(r"Database: `([^`]+)`", text)
            found.append((path, database.group(1) if database else None))
    return found


def user_mcp_registrations(clients: list[str]) -> list[tuple[str, Path, str | None]]:
    """User-level grag MCP registrations that nothing overrides once a project uses push
    delivery: (client, config path, the database it selects, if stated)."""
    locations = {"cursor": Path.home() / ".cursor" / "mcp.json", "claude": Path.home() / ".claude.json"}
    found = []
    for client in clients:
        path = locations.get(client)
        if path is None:
            continue
        try:
            entry = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {}).get("grag")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(entry, dict):
            args = [str(a) for a in entry.get("args", [])]
            found.append((client, path, args[args.index("--db") + 1] if "--db" in args[:-1] else None))
    return found


def plan_push_ops(clients: list[str], project_root: Path, db_path: Path, *, claude_md: bool = True) -> list[WriteOp | DeleteOp | SkipOp]:
    """Hooks for Claude Code and Cursor, the Cursor rule and the push CLAUDE.md block.
    Other harnesses use the files layer only. (identity_ops ignores `.grag/brief/`.)

    Push registers no MCP server or skill, so the project-level ones an earlier
    MCP-delivery init wrote are removed (user-modified skills are left in place).
    """
    ops: list[WriteOp | DeleteOp | SkipOp | None] = []
    if "claude" in clients:
        ops.append(_hooks_op(project_root / ".claude" / "settings.json", "claude", db_path))
        ops.append(_remove_json_entry(project_root / ".mcp.json", "mcpServers"))
    if "cursor" in clients:
        ops.append(_hooks_op(project_root / ".cursor" / "hooks.json", "cursor", db_path))
        ops.append(_rule_op(project_root))
        ops.append(_remove_json_entry(project_root / ".cursor" / "mcp.json", "mcpServers"))
    if claude_md:
        path = claude_md_path(project_root)
        op = plan_claude_md_op(project_root, db_path)
        block = _push_md_block(db_path)
        text = op.before.text
        span = _block_span(path, text) if op.before.data is not None else None
        newline = "\r\n" if "\r\n" in text else "\n"
        block = block.replace("\n", newline)
        if span is not None:
            content = text[: span[0]] + block + text[span[1]:]
        elif op.before.data is not None:
            content = text + (newline if text.endswith("\n") else newline * 2) + block + newline
        else:
            content = block + "\n"
        ops.append(WriteOp(path, content, op.before))
    return [op for op in ops if op is not None] + plan_skill_removal_ops(clients, project_root)


def plan_push_removal_ops(clients: list[str], project_root: Path) -> list[WriteOp | DeleteOp]:
    """Drop the hooks and Cursor rule push delivery installed, keeping every other hook."""
    ops: list[WriteOp | DeleteOp | SkipOp | None] = []
    if "claude" in clients:
        ops.append(_hooks_op(project_root / ".claude" / "settings.json", "claude", None))
    if "cursor" in clients:
        ops.append(_hooks_op(project_root / ".cursor" / "hooks.json", "cursor", None))
        ops.append(_rule_op(project_root, remove=True))
    return [op for op in ops if isinstance(op, (WriteOp, DeleteOp))]


# ---------------------------------------------------------------------------
# removal (grag init --remove)
# ---------------------------------------------------------------------------


def _remove_json_entry(path: Path, section: str) -> WriteOp | None:
    """Drop the 'grag' entry from `section` of a JSON config file.

    Returns None when the file doesn't exist or holds no grag entry.
    """
    return _config_op(path, section, None)


def plan_remove_ops(
    clients: list[str], project_root: Path
) -> list[WriteOp | SkipOp | DeleteOp]:
    """Plan the write-ops that undo `grag init` for the given clients."""
    ops: list[WriteOp | SkipOp | DeleteOp | None] = []
    if "claude" in clients:
        ops.append(_remove_json_entry(project_root / ".mcp.json", "mcpServers"))
    if "cursor" in clients:
        ops.append(
            _remove_json_entry(project_root / ".cursor" / "mcp.json", "mcpServers")
        )
    if "windsurf" in clients:
        ops.append(
            _remove_json_entry(
                Path.home() / ".codeium" / "windsurf" / "mcp_config.json",
                "mcpServers",
            )
        )
    if "zed" in clients:
        ops.append(
            _remove_json_entry(
                Path.home() / ".config" / "zed" / "settings.json", "context_servers"
            )
        )
    ops.extend(plan_push_removal_ops(clients, project_root))
    ops.append(plan_claude_md_removal(project_root))
    return [op for op in ops if op is not None] + plan_skill_removal_ops(
        clients, project_root
    )


def plan_claude_md_removal(project_root: Path) -> WriteOp | None:
    """Strip the grag block from CLAUDE.md; None when there is nothing to strip."""
    path = claude_md_path(project_root)
    before = snapshot(path)
    if before.data is None:
        return None
    text = before.text
    span = _block_span(path, text)
    if span is None:
        return None
    start, end = span
    return WriteOp(path, text[:start] + text[end:], before)
