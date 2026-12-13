"""grag CLI: serve / mcp / ingest / ingest-code / status / doctor / export / bench."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import urlsplit

from grag.config import GragConfig, derive_port


def _port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _mounted_mcp_path(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        parsed = None
    invalid_character = any(
        char.isspace()
        or ord(char) < 0x20
        or ord(char) == 0x7F
        or 0xD800 <= ord(char) <= 0xDFFF
        for char in value
    )
    if (
        parsed is None
        or not value.startswith("/")
        or value.startswith("//")
        or value == "/"
        or value == "/api"
        or value.startswith("/api/")
        or value == "/assets"
        or value.startswith("/assets/")
        or parsed.scheme
        or parsed.netloc
        or "?" in value
        or "#" in value
        or "\\" in value
        or invalid_character
    ):
        raise argparse.ArgumentTypeError(
            "mounted MCP path must be a clean URL path under '/' and cannot overlap "
            "'/', '/api', or '/assets'"
        )
    return value


def _config(args: argparse.Namespace) -> GragConfig:
    from grag.project_identity import (
        explicit_database,
        legacy_database,
        project_root,
        read_identity,
        rebase,
    )

    cfg = GragConfig.from_env()
    if getattr(args, "db", None):
        cfg.db_path = Path(args.db)
        # An explicit CLI selector wins over the opposite environment selector.
        cfg.db_dir = None
        cfg.server_url = None
        cfg.server_db = None
    if getattr(args, "db_dir", None):
        # Leave cfg.db_path at its default: its name picks the preferred
        # default db inside db_dir.
        cfg.db_path = GragConfig().db_path
        cfg.db_dir = Path(args.db_dir)
        cfg.server_url = None
        cfg.server_db = None
    if getattr(args, "cmd", None) != "init" and not explicit_database(args):
        moving = getattr(args, "cmd", None) == "relocate"
        root = Path(args.new_root).expanduser().resolve() if moving else project_root()
        identity = read_identity(root, allow_moved=moving)
        legacy = legacy_database(root) if identity is None else None
        if identity:
            db = identity.db_path
            if moving:
                db = rebase(db, Path(args.old_root).expanduser().resolve(), root)
            cfg.db_path = Path(db)
            if args.cmd in ("serve", "mcp", "start") and args.port is None:
                args.port = identity.port
        elif legacy:
            cfg.db_path = legacy[0]
            if moving:
                cfg.db_path = Path(rebase(
                    str(legacy[0]), Path(args.old_root).expanduser().resolve(), root,
                ))
            if args.cmd in ("serve", "mcp", "start") and args.port is None:
                args.port = legacy[1] or derive_port(legacy[0])
        else:
            cfg.db_path = root / "knowledge.lbdb"
    if getattr(args, "cmd", None) in ("serve", "mcp") and args.port is None:
        args.port = 8471
    return cfg


def main(argv: list[str] | None = None) -> int:
    import grag

    # Human output should remain usable on legacy Windows/redirected streams.
    # Keep the selected encoding and escape only unrepresentable characters.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(errors="backslashreplace")

    parser = argparse.ArgumentParser(
        prog="grag", description="LLM-first graph knowledgebase"
    )
    parser.add_argument(
        "--version", action="version", version=f"grag {grag.__version__}"
    )
    db_sel = parser.add_mutually_exclusive_group()
    db_sel.add_argument(
        "--db", default=None, help="path to the .lbdb database file (env: GRAG_DB_PATH)"
    )
    db_sel.add_argument(
        "--db-dir",
        default=None,
        help="directory of .lbdb files for multi-db serving (env: GRAG_DB_DIR)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="run the REST API + UI server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=_port_number, default=None)
    serve.add_argument(
        "--with-mcp",
        action="store_true",
        help="also mount the MCP streamable-http endpoint on this server, so one "
        "process serves UI + REST + MCP against the same live .lbdb (single "
        "writer satisfied; the UI sees MCP writes the moment they land)",
    )
    serve.add_argument(
        "--mcp-path",
        type=_mounted_mcp_path,
        default="/mcp",
        help="HTTP path for the MCP endpoint when --with-mcp is set",
    )

    mcp = sub.add_parser("mcp", help="run the MCP server (stdio or streamable-http)")
    mcp.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "streamable-http"],
        help="MCP transport: stdio (default, one process per client) or "
        "streamable-http (one shared server many clients connect to)",
    )
    mcp.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind host (non-loopback streamable-http requires GRAG_API_TOKEN)",
    )
    mcp.add_argument(
        "--port",
        type=_port_number,
        default=None,
        help="port for streamable-http transport or the --auto-serve target port (default 8471)",
    )
    mcp.add_argument(
        "--path", default="/mcp", help="HTTP endpoint path (streamable-http)"
    )
    mcp.add_argument(
        "--auto-serve",
        action="store_true",
        help=(
            "proxy stdio to 'grag serve --with-mcp' at --port, starting it as a "
            "background daemon if not already running; the proxy holds no write lock "
            "so the browser UI and LLM tools work simultaneously"
        ),
    )
    mcp.add_argument(
        "--server-url",
        default=None,
        help=(
            "proxy stdio to an already-running remote grag server at this origin "
            "(e.g. https://grag.example.com); never starts a local daemon, "
            "reconnects when the server restarts (env: GRAG_SERVER_URL; send "
            "GRAG_API_TOKEN as the bearer token)"
        ),
    )
    mcp.add_argument(
        "--server-db",
        default=None,
        help="database name (x-grag-db header) when the remote server runs "
        "--db-dir multi-db mode (env: GRAG_SERVER_DB)",
    )
    mcp.add_argument(
        "--insecure-http",
        action="store_true",
        help="allow a plain-http --server-url to a non-loopback host "
        "(env: GRAG_ALLOW_INSECURE_HTTP=1)",
    )

    ingest = sub.add_parser("ingest", help="ingest files into the graph")
    ingest.add_argument("paths", nargs="+", help="files or directories (.md/.txt/.json/.jsonl)")
    ingest.add_argument(
        "--json-mode", choices=("records", "document"), default="records",
        help="interpret .json as document records (default) or ordinary JSON source text; JSONL remains records",
    )
    ingest.add_argument(
        "--sections",
        action="store_true",
        help="section-aware Markdown ingest: Document/Section nodes from the "
        "heading hierarchy, chunks linked to their section, backtick-mentioned "
        "code symbols linked to the code graph (recommended for specs)",
    )

    ingest_code = sub.add_parser(
        "ingest-code", help="ingest code structure (Repo/Module/Class/Function)"
    )
    ingest_code.add_argument("paths", nargs="*")
    ingest_code.add_argument("--root", type=Path, help="enclosing source root for selected paths")
    ingest_code.add_argument("--replace-scope", action="store_true", help="replace the saved scope under --root; no paths removes its code index")
    ingest_code.add_argument("--no-calls", action="store_true", help="skip CALLS edges")
    ingest_code.add_argument(
        "--max-file-kb", type=int, default=1024, help="skip files larger than this (KB)"
    )

    remember = sub.add_parser("remember", help="save or correct a memory in the selected graph")
    remember.add_argument("text", nargs="?", help="memory text; stored as body on preset tables (omit to keep the current text)")
    remember.add_argument("--title", help="title (tables with a title column, e.g. the memory preset)")
    remember.add_argument("--status", help="status (tables with a status column)")
    remember.add_argument("--scope", help="scope (tables with a scope column)")
    remember.add_argument("--id", help="stable memory key (default: a new UUID)")
    remember.add_argument("--label", default="Memory")
    remember.add_argument("--source", help="provenance (default for a new memory: 'grag remember'; an update keeps the stored source)")
    remember.add_argument("--expected-revision", help="guard a revision of an existing memory")
    remember.add_argument("--track-history", action="store_true", help="retain correction history; creates only unless --expected-revision is supplied")
    remember.add_argument("--reason", help="reason for this edit (also enables history)")
    remember.add_argument("--operation-id", help="durable retry ID; requires --id and an identical payload on retry")
    remember.add_argument("--create-only", action="store_true",
                          help="fail with a conflict if the ID already exists (no history unless --track-history)")
    remember.add_argument("--overwrite", action="store_true",
                          help="deliberately replace an existing ID; with --track-history/--reason the old value is kept in history")
    remember.add_argument("--json", action="store_true")
    inspect_node = sub.add_parser("inspect", help="read one whole node and its current revision (unfiltered; query response limits apply)")
    inspect_node.add_argument("node_id", help="canonical Label:key")
    inspect_node.add_argument("--freshness", choices=["allow_stale", "wait", "require"], default="allow_stale")
    inspect_history = inspect_node.add_mutually_exclusive_group()
    inspect_history.add_argument("--history", action="store_true",
                                 help="also list the correction history and show the version the last correction replaced")
    inspect_history.add_argument("--revision", type=int, metavar="SEQUENCE",
                                 help="show one saved version by its history sequence number (not the revision token)")
    inspect_node.add_argument("--history-before", type=int, metavar="SEQUENCE",
                              help="continue --history using its next_before cursor")
    inspect_node.add_argument("--json", action="store_true")
    retire = sub.add_parser("retire", help="retract a memory from current retrieval, preserving content, relationships and history")
    retire.add_argument("node_id", help="canonical Label:key")
    retire.add_argument("--expected-revision", required=True, help="current token from inspect; never 'absent'")
    retire.add_argument("--source", help="source supporting retirement (omitted preserves provenance)")
    retire.add_argument("--reason", help="reason for retiring this memory")
    retire.add_argument("--operation-id", help="durable retry ID for this exact retirement")
    retire.add_argument("--json", action="store_true")
    memory = sub.add_parser("memory", help="manage the optional, versioned memory schema preset")
    memory_sub = memory.add_subparsers(dest="memory_cmd", required=True)
    adopt = memory_sub.add_parser(
        "adopt",
        help="add the memory preset (Decision/Insight/Task/Question with title, body, status, scope); "
        "additive and repeatable: existing tables are never dropped or retyped, conflicts are reported",
    )
    adopt.add_argument("--allow-similar", action="store_true", help="create preset tables even when a near-duplicate table exists")
    adopt.add_argument("--json", action="store_true")
    brief = sub.add_parser("brief", help="prototype: deliver saved memory as Markdown briefs without tool calls")
    brief_sub = brief.add_subparsers(dest="brief_cmd", required=True)
    brief_show = brief_sub.add_parser("show", help="print the index, or the records a prompt selects")
    brief_show.add_argument("--prompt", help="select records for this prompt (live freshness)")
    brief_show.add_argument("--explain", action="store_true", help="print the gate's per-candidate stems")
    brief_sync = brief_sub.add_parser("sync", help="write INDEX.md and one file per current memory record")
    brief_sync.add_argument("--out", default=".grag/brief", help="output directory (default: .grag/brief)")
    brief_hook = brief_sub.add_parser("hook", help="harness hook adapter: reads the event on stdin; never fails")
    brief_hook.add_argument("harness", choices=["claude", "cursor"])
    search = sub.add_parser("search", help="retrieve knowledge from the selected graph")
    search.add_argument("query")
    search.add_argument("--label", action="append", dest="labels")
    context = sub.add_parser("context", help="retrieve context around Label:key node IDs")
    context.add_argument("node_ids", nargs="+")
    history_mode = context.add_mutually_exclusive_group()
    history_mode.add_argument("--history", action="store_true", help="list a node's correction history")
    history_mode.add_argument("--revision", type=int, help="read a historical snapshot by sequence, not a revision token")
    context.add_argument("--history-before", type=int, help="continue history using its next_before cursor; requires --history")
    for retrieval in (search, context):
        retrieval.add_argument("--tokens", type=int, default=2000)
        retrieval.add_argument("--hops", type=int, default=1)
        retrieval.add_argument("--freshness", choices=["allow_stale", "wait", "require"], default="allow_stale")
        retrieval.add_argument("--evidence", choices=["current", "all"], default="current", help="all includes obsolete or disputed evidence with its qualifiers")
        retrieval.add_argument("--json", action="store_true")

    status = sub.add_parser("status", help="inspect database, server and client registrations without opening the graph")
    status.add_argument("--json", action="store_true", help="machine-readable installation and registration discovery")
    status.add_argument("--verbose", "-v", action="store_true", help="show every server, full paths, runtime details and raw index state")

    start = sub.add_parser(
        "start",
        help="start the server as a background daemon (frees the terminal; "
        "logs to ~/.grag/logs/)",
    )
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument(
        "--port",
        type=_port_number,
        default=None,
        help="port to bind (default: per-database derived port)",
    )
    start.add_argument(
        "--no-mcp",
        action="store_true",
        help="serve UI + REST only, without the MCP endpoint",
    )
    start.add_argument(
        "--mcp-path",
        type=_mounted_mcp_path,
        default="/mcp",
        help="mounted MCP path (default: /mcp)",
    )

    restart = sub.add_parser(
        "restart",
        help="stop the background server for this database (if any) and start a "
        "fresh one — picks up code changes",
    )
    restart.add_argument(
        "--host", default=None, help="bind host (default: preserve current setting)"
    )
    restart.add_argument(
        "--port",
        type=_port_number,
        default=None,
        help="port (default: preserve current setting)",
    )
    restart_mcp = restart.add_mutually_exclusive_group()
    restart_mcp.add_argument(
        "--with-mcp", dest="with_mcp", action="store_true", help="enable MCP"
    )
    restart_mcp.add_argument(
        "--no-mcp", dest="with_mcp", action="store_false", help="disable MCP"
    )
    restart.set_defaults(with_mcp=None)
    restart.add_argument(
        "--mcp-path",
        type=_mounted_mcp_path,
        default=None,
        help="MCP path (default: preserve current setting)",
    )
    restart.add_argument(
        "--force",
        action="store_true",
        help="allow the one-time restart of a legacy/unverified registration",
    )

    stop = sub.add_parser("stop", help="stop the background server for this database")
    stop.add_argument(
        "-a",
        "-all",
        "--all",
        action="store_true",
        help="stop every running grag server on the system, not just this database's",
    )
    stop.add_argument(
        "--force",
        action="store_true",
        help="also signal live legacy/unverified pidfile entries (unsafe; use only "
        "when you have independently confirmed the recorded PID)",
    )
    doctor = sub.add_parser(
        "doctor",
        help="check actual offline install readiness and server status",
    )
    doctor.add_argument("--prepare", action="store_true", help="allow missing extension/model/grammar downloads; never opens the project DB")
    doctor.add_argument("--json", action="store_true", help="machine-readable install checks (exit 1 if required capabilities fail)")
    doctor.add_argument("--timeout", type=float, help="seconds per isolated probe (default 30; 300 with --prepare)")
    doctor.add_argument("--verify-client", metavar="CLIENT:SCOPE:NAME", help="launch this saved registration and read its existing graph (may start an owner and refresh indexes); list ids with status")

    export = sub.add_parser(
        "export", help="capture a verified JSONL snapshot (including history and retry receipts)"
    )
    export.add_argument(
        "--out", "-o", default=None, help="output file (default: stdout)"
    )
    export.add_argument(
        "--url",
        default=None,
        help="export from a RUNNING server instead of the local file: streams "
        "GET <url>/api/export with GRAG_API_TOKEN as bearer (online backup; "
        "env: GRAG_SERVER_URL)",
    )
    export.add_argument(
        "--server-db",
        default=None,
        help="with --url: database name on a multi-db (--db-dir) server",
    )

    import_ = sub.add_parser(
        "import", help="restore and verify a 'grag export' snapshot into a new --db file"
    )
    import_.add_argument("file", help="JSONL file produced by 'grag export'")
    import_.add_argument("--allow-legacy", action="store_true", help="accept v1 files without completion proof, history or retry receipts")

    bench = sub.add_parser("bench", help="codec benchmark (recall / latency / RSS)")
    bench.add_argument("--codec", default=None)

    reindex = sub.add_parser(
        "reindex",
        help="drop and rebuild vector indexes from scratch (use after a crash or WAL recovery)",
    )
    reindex.add_argument(
        "--batch-size", type=int, default=128, help="embedding batch size (default 128)"
    )

    recover = sub.add_parser(
        "recover", help="preserve offline database files and recover a separate copy",
    )
    recover.add_argument(
        "--out-dir", type=Path, default=None,
        help="new recovery bundle directory (default: unique directory beside the database)",
    )
    recover.add_argument(
        "--allow-data-loss", action="store_true",
        help="if strict WAL replay fails, permit partial replay on a fresh copy; committed writes may be lost",
    )
    recover.add_argument(
        "--timeout", type=float, default=300,
        help="maximum seconds per snapshot/replay worker (default: 300)",
    )

    init = sub.add_parser(
        "init",
        help="register grag with your LLM client (MCP config), update CLAUDE.md, "
        "and install the grag SKILL.md for skill-capable harnesses",
    )
    init.add_argument(
        "--client",
        default="auto",
        choices=["auto", "claude", "cursor", "windsurf", "zed", "codex"],
        help="LLM client to configure (default: auto-detect)",
    )
    init.add_argument(
        "--port",
        type=_port_number,
        default=None,
        help="port for the grag serve --with-mcp server (default: a per-project "
        "port derived from the database path, so projects don't collide)",
    )
    init_ingest = init.add_mutually_exclusive_group()
    init_ingest.add_argument(
        "--ingest",
        action="store_true",
        help="also run ingest-code on the current directory right away",
    )
    init_ingest.add_argument(
        "--ingest-if-empty", action="store_true",
        help="index the checkout only when its graph is empty or contains only the init verification record",
    )
    init.add_argument(
        "--memory-preset", action="store_true",
        help="also adopt the optional memory schema preset (same as 'grag memory adopt')",
    )
    init.add_argument(
        "--delivery", choices=["mcp", "push"], default="mcp",
        help="mcp (default): register the grag MCP server and skill. push: no MCP; Claude Code and "
        "Cursor hooks push matching memory into context, rendered briefs live in .grag/brief, and "
        "agents save memory with 'grag remember' (adopts the memory preset)",
    )
    init.add_argument(
        "--global-skill", action="store_true",
        help="install only the user-level grag skill so it is available in new repos; no database or MCP registration",
    )
    init.add_argument(
        "--remove",
        action="store_true",
        help="undo init: remove the grag MCP entry, the CLAUDE.md block, and the "
        "grag SKILL.md (unless locally modified)",
    )
    init.add_argument(
        "--url",
        action="store_true",
        help=(
            "write URL transport instead of stdio+auto-serve — requires 'grag serve "
            "--with-mcp' to be running before the LLM client connects; the client "
            "will not auto-start grag."
        ),
    )
    init.add_argument(
        "--server-url",
        default=None,
        help=(
            "register a remote grag server (https://host[:port]) instead of a "
            "local database: MCP config points 'grag mcp --server-url' at it and "
            "CLAUDE.md documents the shared graph; GRAG_API_TOKEN is read from "
            "the environment at connect time"
        ),
    )
    init.add_argument(
        "--server-db",
        default=None,
        help="with --server-url: database name on a multi-db (--db-dir) server",
    )
    init.add_argument("--no-verify", action="store_true", help="write configuration only; leave client readiness explicitly unverified")
    init.add_argument(
        "--no-mcp",
        action="store_true",
        help="skip MCP config — only update CLAUDE.md",
    )
    init.add_argument(
        "--no-claude-md",
        action="store_true",
        help="skip CLAUDE.md — only write MCP config",
    )
    init.add_argument(
        "--no-skill",
        action="store_true",
        help="skip SKILL.md — only write MCP config and CLAUDE.md",
    )
    init.add_argument(
        "--dry-run",
        action="store_true",
        help="show proposed file diffs without creating files or backups",
    )

    relocate = sub.add_parser("relocate", help="reconcile an indexed checkout after moving its folder")
    relocate.add_argument("old_root", help="previous absolute checkout path")
    relocate.add_argument("new_root", help="current checkout directory")
    relocate.add_argument("--dry-run", action="store_true", help="preview graph and local config changes without writing")

    args = parser.parse_args(argv)
    from grag.project_files import ProjectConfigError

    if args.cmd in {"doctor", "status"}:
        import math

        from grag.diagnostics import run as diagnostic_command

        if args.cmd == "doctor" and args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
            parser.error("doctor --timeout must be a finite positive number")
        return diagnostic_command(args)

    if args.cmd == "init" and args.global_skill:
        try:
            return _global_skill_command(args)
        except (ProjectConfigError, OSError) as exc:
            print(f"grag init: {exc}", file=sys.stderr)
            return 1

    try:
        cfg = _config(args)
    except (ProjectConfigError, OSError, ValueError) as exc:
        print(f"grag {args.cmd}: {exc}", file=sys.stderr)
        return 1

    if args.cmd == "serve":
        import os
        import secrets

        import uvicorn

        from grag.admin import (
            DaemonLifecycleError,
            _prepare_server_target,
            remove_pidfile,
            server_target,
            write_pidfile,
        )
        from grag.api.main import create_app
        from grag.core.errors import GragError

        if getattr(args, "with_mcp", False):
            cfg.mcp_path = args.mcp_path
        # The bind host drives the REST Host-header allow-list and the MCP
        # endpoint's DNS-rebinding allow-list, not just uvicorn's socket.
        cfg.host = args.host
        shutdown_token = secrets.token_urlsafe(32)
        # Register in ~/.grag/run/ so 'grag status' / 'grag stop' can find us.
        target = server_target(cfg)
        try:
            # A foreground serve should recover from a confirmed-dead daemon
            # registration just like `start` and MCP auto-serve do.
            _prepare_server_target(target)
        except DaemonLifecycleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        claimed = write_pidfile(
            target,
            args.port,
            is_db_dir=cfg.db_dir is not None,
            with_mcp=cfg.mcp_path is not None,
            mcp_path=cfg.mcp_path,
            host=args.host,
            shutdown_token=shutdown_token,
        )
        if not claimed:
            print(
                "Could not safely register this server target; another server or "
                "stale pidfile may already own it. Check 'grag status' before "
                "starting another writer.",
                file=sys.stderr,
            )
            return 1
        app = None
        shutdown_pending = False
        try:
            app = create_app(cfg)
            server = uvicorn.Server(
                uvicorn.Config(
                    app, host=args.host, port=args.port, workers=1,
                    # A reset Windows socket can leave asyncio's listener
                    # waiting for a transport that never detaches. Bound HTTP
                    # draining so lifespan still closes the database safely.
                    timeout_graceful_shutdown=10,
                )
            )
            app.state.shutdown_token = shutdown_token
            app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
            server.run()
        except GragError as exc:
            print(exc.message, file=sys.stderr)
            if exc.hint:
                print(exc.hint, file=sys.stderr)
            return 1
        finally:
            if app is not None:
                outcomes = getattr(app.state, "shutdown_results", None)
                if outcomes is None:
                    outcomes = app.state.registry.close()
                shutdown_pending = any(not result["engine_closed"] for result in outcomes.values())
            if shutdown_pending:
                print(
                    "Database shutdown is still pending or failed; keeping the server "
                    "registration for diagnosis. Check the daemon log. The process may "
                    "remain alive until active work finishes.", file=sys.stderr,
                )
            else:
                remove_pidfile(
                    target, owner_pid=os.getpid(), shutdown_token=shutdown_token
                )
        if shutdown_pending:
            return 1
    elif args.cmd == "mcp":
        server_url = args.server_url or cfg.server_url
        if server_url:
            import asyncio

            from grag.proxy import run_remote_proxy

            asyncio.run(
                run_remote_proxy(
                    server_url,
                    api_token=cfg.api_token,
                    db_name=args.server_db or cfg.server_db,
                    allow_insecure=args.insecure_http or cfg.allow_insecure_http,
                )
            )
        elif getattr(args, "auto_serve", False):
            if cfg.db_dir is not None:
                parser.error(
                    "--db-dir cannot be used with 'mcp --auto-serve'; auto-serve "
                    "currently supports one --db file only. Start 'grag --db-dir "
                    "DIR serve --with-mcp' and configure the MCP client with that "
                    "server URL instead."
                )
            import asyncio

            from grag.proxy import run_proxy

            asyncio.run(run_proxy(cfg.db_path, args.port, api_token=cfg.api_token))
        else:
            from grag.core.errors import GragError
            from grag.mcp_server.server import run

            try:
                run(
                    cfg,
                    transport=args.transport,
                    host=args.host,
                    port=args.port,
                    path=args.path,
                )
            except GragError as exc:
                print(str(exc), file=sys.stderr)
                return 1
    elif args.cmd == "brief":
        from grag.brief import brief_command

        return brief_command(args, cfg)
    elif args.cmd in ("ingest", "ingest-code", "remember", "inspect", "retire", "memory", "search", "context"):
        from pydantic import ValidationError

        from grag.cli_graph import graph_command
        from grag.core.errors import GragError

        try:
            return graph_command(args, cfg)
        except (GragError, ValidationError, OSError) as exc:
            print(f"grag {args.cmd}: {exc}", file=sys.stderr)
            return 1
    elif args.cmd == "start":
        from grag.admin import DaemonLifecycleError, start_daemon

        try:
            print(
                start_daemon(
                    cfg,
                    host=args.host,
                    port=args.port,
                    with_mcp=not args.no_mcp,
                    mcp_path=args.mcp_path,
                )
            )
        except DaemonLifecycleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    elif args.cmd == "restart":
        from grag.admin import DaemonLifecycleError, restart_daemon

        try:
            print(
                restart_daemon(
                    cfg,
                    host=args.host,
                    port=args.port,
                    with_mcp=args.with_mcp,
                    mcp_path=args.mcp_path,
                    force=args.force,
                )
            )
        except DaemonLifecycleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    elif args.cmd == "stop":
        from grag.admin import server_target, stop_all_result, stop_server_result

        outcome = (
            stop_all_result(force=args.force)
            if args.all
            else stop_server_result(server_target(cfg), force=args.force)
        )
        print(outcome.message)
        if not outcome.stopped:
            return 1
    elif args.cmd == "export":
        # JSONL is a portable UTF-8 data stream, including supplementary Unicode.
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict", newline="\n")
        from grag.client import GraphClient
        from grag.core.errors import GragError
        from grag.transfer_io import export_client

        export_cfg = cfg.model_copy(update={
            "server_url": args.url or cfg.server_url,
            "server_db": args.server_db or cfg.server_db,
        })
        try:
            if not export_cfg.server_url and not export_cfg.db_path.is_file():
                raise GragError("Export source database does not exist; select it with --db.")
            with GraphClient(export_cfg) as client:
                n = export_client(client, args.out)
        except (GragError, OSError, UnicodeError) as exc:
            print(f"export failed: {exc}", file=sys.stderr)
            return 1
        if args.out:
            print(f"Exported verified snapshot ({n} lines) to {args.out}", file=sys.stderr)
    elif args.cmd == "import":
        from grag.core.errors import GragError
        from grag.transfer_io import restore_file

        try:
            report = restore_file(cfg, args.file, allow_legacy=args.allow_legacy)
        except (GragError, OSError, UnicodeError) as exc:
            print(f"import failed: {exc}", file=sys.stderr)
            return 1
        print(f"Restored {report['nodes']} node(s), {report['edges']} edge(s), "
              f"{report['history']} history entries and {report['retry_receipts']} retry receipts "
              f"to {report['database']}. Closed and reopened contents verified.")
        for warning in report["warnings"]:
            print(f"  warning: {warning}")
    elif args.cmd == "bench":
        from grag.retrieval.bench import run_bench

        print(run_bench(cfg, codec=args.codec))
    elif args.cmd == "recover":
        from grag.core.errors import GragError
        from grag.recovery import recover_database

        if args.db is None:
            print("Recovery requires an explicit --db <file> selector.", file=sys.stderr)
            return 1
        if args.allow_data_loss:
            print(
                "Partial WAL replay is allowed on the recovery copy. Committed writes may be lost; "
                "the amount cannot be determined automatically.", file=sys.stderr,
            )
        try:
            report = recover_database(
                cfg, out_dir=args.out_dir, allow_data_loss=args.allow_data_loss, timeout=args.timeout,
            )
        except (GragError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Preserved originals and manifest: {report['bundle']}")
        print(f"Verified recovered copy: {report['recovered_db']}")
        if report["data_loss_possible"]:
            print("WARNING: Partial replay was used. Committed writes may be missing.")
        else:
            print("Strict replay succeeded; no lossy fallback was used.")
        print("Original database remains in place. Review the copy before adopting its path.")
        print("Verification checked reopen, checkpoint, table counts, and sample properties; "
              "compare important memories with your source records or backup.")
    elif args.cmd == "reindex":
        from grag.core.engine import Engine
        from grag.retrieval.vectors import node_tables, reindex_embeddings

        engine = Engine(cfg)
        try:
            tables = node_tables(engine)
            total = 0
            for table in tables:
                print(f"Reindexing {table} ...", flush=True)
                n = reindex_embeddings(engine, cfg, table, batch_size=args.batch_size)
                print(f"  {table}: {n} node(s) re-embedded")
                total += n
            engine.execute_write("CHECKPOINT")
            print(f"\nDone. {total} node(s) re-embedded across {len(tables)} table(s).")
        finally:
            engine.close()
    elif args.cmd == "relocate":
        from grag.core.errors import GragError
        from grag.relocation import relocate_checkout

        try:
            relocate_checkout(cfg, Path(args.old_root), Path(args.new_root), dry_run=args.dry_run)
        except (ProjectConfigError, GragError, OSError, RuntimeError) as exc:
            print(f"grag relocate: {exc}", file=sys.stderr)
            return 1
    elif args.cmd == "init":
        from grag.core.errors import GragError
        from grag.project_files import ProjectConfigError

        try:
            return _init_command(args, cfg)
        except (ProjectConfigError, GragError, OSError, RuntimeError) as exc:
            print(f"grag init: {exc}", file=sys.stderr)
            return 1
    return 0



def _init_command(args: argparse.Namespace, cfg: GragConfig) -> int:
    from dataclasses import replace

    from grag.project import (
        DeleteOp,
        SkipOp,
        WriteOp,
        apply_ops,
        detect_clients,
        plan_claude_md_op,
        plan_mcp_ops,
        plan_push_ops,
        plan_push_removal_ops,
        plan_remove_ops,
        plan_skill_ops,
        preview_ops,
    )
    from grag.project_files import ProjectConfigError
    from grag.project_identity import (
        explicit_database,
        identity_ops,
        legacy_database,
        new_identity,
        read_identity,
    )
    from grag.project_identity import (
        project_root as find_root,
    )

    project_root = find_root()
    if project_root == Path.home().resolve():
        raise ProjectConfigError(
            "Your home folder is not a project: init here would edit your user-level skill folders "
            "(~/.claude, ~/.cursor, ~/.agents) and a CLAUDE.md that every project under it loads. "
            "Run grag init inside a project folder. To undo an earlier home setup, delete the grag "
            "section of ~/CLAUDE.md and the grag entry of ~/.mcp.json.")
    if args.ingest_if_empty and (args.server_url or cfg.server_url or args.remove):
        raise ProjectConfigError("--ingest-if-empty needs a local checkout database and cannot be combined with --remove or a remote server.")
    push = args.delivery == "push"
    if push and (args.server_url or cfg.server_url or args.url):
        raise ProjectConfigError("--delivery push needs a local checkout database; it cannot be combined with a remote server or --url.")
    if args.memory_preset and (args.server_url or cfg.server_url or args.remove):
        raise ProjectConfigError("--memory-preset needs a local checkout database and cannot be combined with --remove or a remote server; use 'grag --server-url <url> memory adopt' for a remote graph.")
    if args.client == "codex" and not args.no_mcp and not args.remove:
        raise ProjectConfigError("Codex MCP registration is not managed by init. Use --client codex --no-mcp for local setup/CLI access, or --global-skill for the skill alone.")
    clients = (
        detect_clients(project_root) if args.client == "auto" else [args.client]
    )
    if args.remove:
        remove_ops = plan_remove_ops(clients, project_root)
        if not remove_ops:
            print("Nothing to remove — no grag entries found.")
            return 0
        if args.dry_run:
            preview_ops(remove_ops)
        else:
            print("Removing grag configuration:")
            apply_ops(remove_ops)
        return 0

    identity = read_identity(project_root, allow_moved=True)
    copied = identity is not None and Path(identity.root) != project_root
    if copied and identity and not Path(identity.root).exists():
        raise ProjectConfigError(
            "Checkout moved; run grag relocate <old-root> <new-root> before init"
        )
    if copied:
        identity = None
    if cfg.db_dir is not None:
        raise ProjectConfigError("init selects one database; use --db <file>, not --db-dir")
    explicit = explicit_database(args)
    legacy = (
        legacy_database(project_root)
        if not identity and not copied and not explicit and not args.server_url else None
    )
    db_path: Path | None
    if explicit:
        db_path = cfg.db_path.expanduser().resolve()
    elif identity:
        db_path = Path(identity.db_path)
    else:
        db_path = legacy[0] if legacy else None
    if db_path is None and not copied and (project_root / "knowledge.lbdb").exists():
        db_path = project_root / "knowledge.lbdb"
    if db_path is None and not copied and not args.server_url:
        old_default = Path.home() / ".grag" / f"{project_root.name}.lbdb"
        if old_default.exists():
            raise ProjectConfigError(
                f"Legacy database {old_default} exists, but ownership is unknown. "
                "Use --db <file> init to adopt it or choose a different database explicitly."
            )
    port = args.port
    if port is None and db_path is not None and not args.server_url:
        from grag.admin import find_server

        owner = find_server(db_path)
        if owner:
            port = owner.port
    if port is None:
        if identity and db_path == Path(identity.db_path):
            port = identity.port
        elif legacy:
            port = legacy[1]
    identity = (
        replace(identity, db_path=str(db_path), port=port or derive_port(db_path))
        if identity and db_path else new_identity(project_root, db_path, port)
    )
    db_path, port = Path(identity.db_path), identity.port

    server_url = args.server_url
    if server_url:
        from grag.proxy import validate_server_url

        try:
            server_url = validate_server_url(server_url, allow_insecure=True)
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.ingest:
            print(
                "--ingest is ignored with --server-url: ingest on the server "
                "host (or POST /api/jobs/ingest/code) instead.",
                file=sys.stderr,
            )
            args.ingest = False

    ops: list[WriteOp | SkipOp | DeleteOp] = []
    mcp_ops = []
    if push:
        ops.extend(plan_push_ops(clients, project_root, db_path, claude_md=not args.no_claude_md))
    else:
        ops.extend(plan_push_removal_ops(clients, project_root))  # switching back from push delivery
    if not args.no_mcp and not push:
        mcp_ops = plan_mcp_ops(clients, project_root, db_path, stdio=not args.url, port=port, server_url=server_url, server_db=args.server_db, auto_embed=not args.ingest_if_empty)
        ops.extend(mcp_ops)
    if not args.no_claude_md and not push:
        ops.append(
            plan_claude_md_op(
                project_root,
                db_path,
                port=port,
                server_url=server_url,
                server_db=args.server_db,
            )
        )
    if not args.no_skill and not push:
        ops.extend(plan_skill_ops(clients, project_root))

    if not server_url:
        ops.extend(identity_ops(project_root, identity, ignore=("/project.json", "/brief/") if push else ("/project.json",)))

    if args.dry_run:
        preview_ops(ops)
        if args.memory_preset or push:
            print(f"Would adopt the memory preset in {db_path}")
        if push:
            print(f"Would render memory briefs into {project_root / '.grag' / 'brief'}")
        return 0

    if args.ingest_if_empty:
        from grag.onboarding import initial_mapping_needed

        cfg.db_path = db_path
        if db_path.exists() and not initial_mapping_needed(cfg):
            import json

            print(json.dumps({"status": "skipped", "reason": "existing_graph_content", "database": str(db_path)}))
            return 0

    print("Writing:")
    apply_ops(ops)

    print(f"Database: {server_url or db_path}")
    from grag.project import parent_grag_sections

    for path, named in parent_grag_sections(project_root):
        suffix = f" for {named}" if named and Path(named).expanduser().resolve() != db_path.resolve() else ""
        print(f"Warning: {path} has its own grag section{suffix}. Claude Code loads it in this project too, "
              "so agents get two sets of grag instructions. Delete that section (between its grag markers) "
              "unless you want both.")
    if mcp_ops and not args.no_verify:
        from grag.onboarding import verify_registrations

        for report in verify_registrations([op.path for op in mcp_ops], project_root):
            print(f"Verified MCP write/read: {report['registration']}\n  Runtime: {report['runtime']} ({report['tools']} tools)")
    elif mcp_ops:
        print("Client connection unverified (--no-verify). Rerun init to verify it.")

    if args.memory_preset or push:
        from grag.cli_graph import preset_lines
        from grag.client import GraphClient
        from grag.core.types import DefineSchemaRequest

        cfg.db_path = db_path
        with GraphClient(cfg) as client:
            result = client.call("define_schema", DefineSchemaRequest(preset="memory"))
            print("\n" + "\n".join(preset_lines(result["preset"], client.target)))
            if push:
                from grag.brief import sync

                rendered = sync(client, project_root / ".grag" / "brief")
                print(f"Rendered {rendered['records']} memory brief(s) into {project_root / '.grag' / 'brief'}")

    if args.ingest_if_empty:
        import json

        from grag.onboarding import ingest_if_empty

        cfg.db_path = db_path
        print("\nInitial project mapping:")
        print(json.dumps(ingest_if_empty(cfg, project_root), ensure_ascii=False))
    elif args.ingest:
        from grag.ingest.code import ingest_code_paths

        cfg.db_path = db_path
        print(f"\nIngesting code from {project_root} ...")
        summary = ingest_code_paths(cfg, [project_root])
        print(summary)

    if push:
        from grag.project import user_mcp_registrations

        for harness, config_path, selected in user_mcp_registrations(clients):
            other = selected and Path(selected).expanduser().resolve() != db_path.resolve()
            print(f"Warning: {config_path} registers grag MCP for all {harness} projects"
                  + (f" (database {selected})" if other else "")
                  + ". In a push project nothing overrides it, so agents may still call it"
                  + (" and query that other database" if other else "")
                  + ". Remove that entry if you want push delivery only.")
        hooked = [c for c in clients if c in ("claude", "cursor")]
        others = [c for c in clients if c not in ("claude", "cursor")]
        print(
            "\nDone (push delivery). Next steps:\n"
            f"  1. Restart {', '.join(hooked) or 'your client'} so it loads the grag hooks. The first session "
            "starts the grag server in the background; memory arrives from the next prompt on.\n"
            "  2. Save memory from any session with 'grag remember' (see the grag block in CLAUDE.md).\n"
            + (f"  Note: {', '.join(others)} get no hooks; point them at .grag/brief/INDEX.md.\n" if others else "")
        )
        return 0
    if server_url:
        print(
            "\nDone. Next steps:\n"
            "  1. Export GRAG_API_TOKEN in the environment your MCP client "
            "runs in (the config references it, never stores it).\n"
            "  2. Restart your MCP client (Claude Code / Cursor / ...) so it "
            "picks up the config.\n"
            f"  3. Browse the shared graph: {server_url}/"
        )
        return 0
    print(
        "\nDone. Next steps:\n"
        "  1. Restart your MCP client (Claude Code / Cursor / ...) so it "
        "picks up the config.\n"
        + (
            ""
            if args.ingest or args.ingest_if_empty
            else "  2. Index this repo (ask your agent to run ingest_code, "
            f"or run:\n       grag --db {db_path} ingest-code {project_root})\n"
        )
        + f"  {'2' if args.ingest or args.ingest_if_empty else '3'}. Browse the graph once the server "
        f"is up: http://127.0.0.1:{port}/\n"
        f"     (check with: grag --db {db_path} status)"
    )
    return 0


def _global_skill_command(args: argparse.Namespace) -> int:
    from grag.project import apply_ops, plan_global_skill_ops, preview_ops
    from grag.project_files import ProjectConfigError

    if any((args.db, args.db_dir, args.port, args.ingest, args.ingest_if_empty, args.memory_preset, args.delivery != "mcp",
            args.server_url, args.server_db, args.url, args.no_mcp,
            args.no_claude_md, args.no_skill, args.no_verify)):
        raise ProjectConfigError("--global-skill supports --client, --dry-run and --remove only; it does not configure a project or database.")
    ops = plan_global_skill_ops(args.client, remove=args.remove)
    if args.dry_run:
        preview_ops(ops)
    else:
        apply_ops(ops)
        print("Global grag skill removed." if args.remove else
              "Global grag skill installed. Open a repository and invoke /grag (or your harness's skill picker). No database was opened.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
