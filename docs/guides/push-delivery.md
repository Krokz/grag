# Push memory into context (preview)

Instead of an agent calling grag's MCP tools, push delivery puts saved memory in
front of it as plain Markdown, so reading memory needs no tool calls. Opt-in, for
Claude Code and Cursor.
{ .grag-lead }

```sh
grag init --delivery push            # add --client cursor for Cursor
```

This sets up:

| Piece | Where | What it does |
|---|---|---|
| Hooks | `.claude/settings.json` (Claude Code) and `.cursor/hooks.json` (Cursor) | At session start they inject the list of saved notes, or a one-line reminder to save while there are none. For each prompt they inject the matching note, with a freshness line computed at that moment. |
| Rendered briefs | `.grag/brief/INDEX.md` plus one file per record | Refreshed at session start and after every `grag remember`. Local and gitignored. |
| Pointer | a grag block in `CLAUDE.md`, and `.cursor/rules/grag-memory.mdc` | Tells the agent where the briefs are and how to save memory, including a capture step: save a stated decision or a reusable finding before the final answer. |

`init` also adopts the [memory preset](../reference/schema.md#optional-memory-preset)
(Decision, Insight, Task, Question) and registers **no** MCP server or skill. Switching
a project from MCP delivery removes the project's grag MCP entry and grag skills; a
skill you edited stays, with a note. Running plain `init` later switches back and drops
the hooks. Records saved before the preset (with `name` and `rationale` rather than
`title` and `body`) are matched and shown too.

A new project starts with no notes, so nothing is pushed until agents (or you) save
something. Run `init` inside the project folder, never in your home folder: Claude
Code also loads `CLAUDE.md` files from parent folders, and `init` warns when one of
them has its own grag section.

## How it behaves

- **Server:** hooks only read through a running grag server. If none is running,
  the hook starts one in the background (at most once a minute); memory arrives
  from the next prompt on. A hook never blocks a prompt, and never
  creates or opens the database itself.
- **Selection:** grag searches memory, then a deterministic rule picks at most one
  note per prompt, or none when nothing clearly matches. Words that just name the
  checkout don't count. A note already shown in a session is not repeated, and
  notes are shown again after `/compact` or `/clear`.
- **Cursor:** Cursor can't add context to a submitted prompt, so the note arrives
  after the agent's first tool call for that prompt. A prompt answered without any
  tool gets no note.
- **Freshness:** only files the note cites are checked. A change elsewhere can
  still make a note stale without a warning.

## Save and correct memory

Agents, and you, write memory with the CLI:

```sh
grag remember "Keep retries at two within 30 s." --label Decision --id retry-budget \
  --title "Retry budget" --scope "billing" --source "design review 2026-09-28" --track-history
grag remember --label Decision --id retry-budget --status superseded \
  --expected-revision <revision> --reason "new SLA"
```

Each pushed note shows its `Label:key` and revision, so a correction needs no read
first. `grag remember` reports whether the previous version was kept, and
`grag inspect Decision:retry-budget --history` shows the history with the version the
last correction replaced. Init tells agents to run each `grag` command on its own:
permission rules such as `Bash(grag remember:*)` don't match commands joined with
`;`, `&&`, a pipe or a function definition. An update without `--source` keeps the stored source, and with it the cited-file
checks. Cite files by path from the checkout root (for example `billing/retry.py:12`);
`grag remember` resolves them against the checkout it runs in. Records saved before
this took effect get their checks on their next text or source correction.

## Remove it

`grag init --remove` (with the same `--client`) removes grag's hooks and rule and
keeps any other hooks in those files.
