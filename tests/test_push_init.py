"""`grag init --delivery push`: hooks and briefs instead of MCP, merged safely and removable."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from grag.cli import main


@pytest.fixture()
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".cursor").mkdir()
    for key in ("GRAG_DB_PATH", "GRAG_DB_DIR", "GRAG_SERVER_URL", "GRAG_EMBED_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GRAG_AUTO_REFRESH_CODE", "0")
    monkeypatch.setenv("GRAG_BUFFER_POOL_MB", "128")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr("grag.admin.find_server", lambda db: None)
    monkeypatch.chdir(root)
    # A user's own hooks and settings must survive.
    (root / ".cursor/hooks.json").write_text(json.dumps({"version": 1, "hooks": {"stop": [{"command": "./notify.sh"}]}}))
    (root / ".claude").mkdir()
    (root / ".claude/settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))
    return root, tmp_path / "memory.lbdb"


def test_push_init_writes_hooks_rule_and_briefs_without_mcp(project, capsys):
    root, db = project
    args = ["--db", str(db), "init", "--client", "claude", "--no-verify", "--delivery", "push"]
    assert main([*args, "--dry-run"]) == 0 and not (root / ".grag/brief").exists()
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "Rendered 0 memory brief(s)" in out and "Done (push delivery)" in out
    claude = json.loads((root / ".claude/settings.json").read_text())
    assert claude["permissions"] == {"allow": ["Bash(ls)"]}
    assert "brief hook claude" in claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert claude["hooks"]["SessionStart"][0]["matcher"] == "startup|resume|clear|compact"
    assert not (root / ".mcp.json").exists() and not (root / ".claude/skills").exists()
    block = (root / "CLAUDE.md").read_text()
    assert "push delivery" in block and "grag remember" in block
    # Agents learn to read history and to keep grag commands standalone, so allow rules match them.
    assert "grag inspect <Label:key> --history" in block and "as its own shell command" in block
    assert "/brief/" in (root / ".grag/.gitignore").read_text()
    assert (root / ".grag/brief/INDEX.md").exists()
    # Cursor too, keeping the user's own hook; repeat runs change nothing.
    cursor_args = [*args[:4], "cursor", *args[5:]]
    assert main(cursor_args) == 0
    hooks = json.loads((root / ".cursor/hooks.json").read_text())
    assert hooks["hooks"]["stop"] == [{"command": "./notify.sh"}]
    assert all("brief hook cursor" in hooks["hooks"][e][0]["command"] for e in ("sessionStart", "beforeSubmitPrompt", "postToolUse"))
    rule = (root / ".cursor/rules/grag-memory.mdc").read_text()
    assert "alwaysApply: true" in rule  # Cursor gets the same write guide as CLAUDE.md
    assert "grag remember" in rule and "--history" in rule and "as its own shell command" in rule
    before = (root / ".cursor/hooks.json").read_text()
    assert main(cursor_args) == 0 and (root / ".cursor/hooks.json").read_text() == before


def test_remove_drops_only_grag_hooks(project):
    root, db = project
    for client in ("claude", "cursor"):
        assert main(["--db", str(db), "init", "--client", client, "--no-verify", "--delivery", "push"]) == 0
    assert main(["--db", str(db), "init", "--client", "cursor", "--remove"]) == 0
    assert json.loads((root / ".cursor/hooks.json").read_text()) == {"version": 1, "hooks": {"stop": [{"command": "./notify.sh"}]}}
    assert not (root / ".cursor/rules/grag-memory.mdc").exists()
    assert main(["--db", str(db), "init", "--client", "claude", "--remove"]) == 0
    assert json.loads((root / ".claude/settings.json").read_text()) == {"permissions": {"allow": ["Bash(ls)"]}}


def test_push_refuses_remote_servers(project):
    assert main(["init", "--delivery", "push", "--server-url", "https://grag.example.com"]) == 1


def test_push_warns_about_user_level_mcp_registrations(project, capsys, tmp_path):
    _, db = project
    user = tmp_path / "home" / ".cursor"
    user.mkdir(parents=True)
    (user / "mcp.json").write_text(json.dumps({"mcpServers": {"grag": {"command": "grag", "args": ["--db", str(tmp_path / "other.lbdb"), "mcp"]}}}))
    assert main(["--db", str(db), "init", "--client", "cursor", "--no-verify", "--delivery", "push"]) == 0
    out = capsys.readouterr().out
    assert "registers grag MCP for all cursor projects" in out and "query that other database" in out


def test_init_refuses_the_home_folder_and_subfolders_never_resolve_to_it(project, tmp_path, monkeypatch, capsys):
    from grag.project_identity import project_root

    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor/mcp.json").write_text('{"mcpServers": {}}')  # user-level config, not a project marker
    (home / "notes").mkdir()
    assert project_root(home / "notes") == home / "notes"
    monkeypatch.chdir(home)
    assert main(["--db", str(tmp_path / "home.lbdb"), "init", "--client", "claude", "--delivery", "push"]) != 0
    assert "home folder is not a project" in capsys.readouterr().err
    assert not (home / "CLAUDE.md").exists() and not (home / ".claude").exists()


def test_init_warns_about_a_parent_claude_md_grag_section(project, tmp_path, capsys):
    root, db = project
    (tmp_path / "CLAUDE.md").write_text("<!-- grag:start -->\n## grag\n\nDatabase: `/elsewhere/other.lbdb`\n<!-- grag:end -->\n")
    assert main(["--db", str(db), "init", "--client", "claude", "--no-verify", "--delivery", "push"]) == 0
    out = capsys.readouterr().out
    assert f"Warning: {tmp_path / 'CLAUDE.md'} has its own grag section for /elsewhere/other.lbdb." in out
    block = (root / "CLAUDE.md").read_text()
    assert "Capture step:" in block and "before your final answer" in block


def test_init_follows_a_claude_md_symlink_inside_the_project(project, tmp_path):
    root, db = project
    (root / "AGENTS.md").write_text("# Agents\n")
    (root / "CLAUDE.md").symlink_to("AGENTS.md")
    args = ["--db", str(db), "init", "--client", "claude", "--no-verify"]
    assert main([*args, "--delivery", "push"]) == 0
    assert (root / "CLAUDE.md").is_symlink() and "push delivery" in (root / "AGENTS.md").read_text()
    assert main([*args, "--remove"]) == 0
    assert (root / "CLAUDE.md").is_symlink() and "grag" not in (root / "AGENTS.md").read_text()
    # A link to code, or leaving the project, is still refused.
    (root / "main.py").write_text("print()\n")
    (root / "CLAUDE.md").unlink()
    (root / "CLAUDE.md").symlink_to("main.py")
    assert main([*args, "--delivery", "push"]) == 1 and (root / "main.py").read_text() == "print()\n"
    outside = tmp_path / "elsewhere.md"
    outside.write_text("mine\n")
    (root / "CLAUDE.md").unlink()
    (root / "CLAUDE.md").symlink_to(outside)
    assert main([*args, "--delivery", "push"]) == 1 and outside.read_text() == "mine\n"


def test_switching_delivery_leaves_only_the_chosen_one(project):
    root, db = project
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    args = ["--db", str(db), "init", "--client", "claude", "--no-verify"]
    assert main(args) == 0
    assert "grag" in json.loads((root / ".mcp.json").read_text())["mcpServers"]
    assert list(root.glob("*/skills/grag/SKILL.md"))
    # Push registers no MCP server or skill, so the ones MCP delivery wrote go.
    assert main([*args, "--delivery", "push"]) == 0
    assert json.loads((root / ".mcp.json").read_text())["mcpServers"] == {"other": {"command": "x"}}
    assert not list(root.glob("*/skills/grag/SKILL.md"))
    # And back: MCP delivery drops the push hooks, keeping the user's settings.
    assert main(args) == 0
    assert json.loads((root / ".claude/settings.json").read_text()) == {"permissions": {"allow": ["Bash(ls)"]}}
    assert "grag" in json.loads((root / ".mcp.json").read_text())["mcpServers"]
