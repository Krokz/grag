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
| Rendered briefs | `.grag/brief/INDEX.md` plus one file per current record | Refreshed at session start, after every `grag remember` or `grag retire`, and by a running server after memory writes from any client. Local and gitignored. |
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
- **Selection:** grag searches memory and picks at most one note per prompt, or none
  when nothing clearly matches. A deterministic word rule picks notes whose title words
  the prompt repeats; words that just name the checkout don't count. With local
  embeddings on (the default `BAAI/bge-small-en-v1.5`), a calibrated similarity check
  also picks a paraphrased question's note when one note clearly leads, and drops a word
  match the embedding finds unrelated. Without embeddings, or with a model grag has no
  calibration for, only the word rule runs (`GRAG_BRIEF_SEMANTIC_MIN` sets a floor for
  another model). A note already shown in a session is not repeated, and notes are
  shown again after `/compact` or `/clear`.
- **Notes saved without a label:** a plain `grag remember "<text>"` saves a `Memory`
  record. Push lists and delivers those too, titled by their first sentence.
- **Cursor:** Cursor can't add context to a submitted prompt, so the note arrives
  after the agent's first tool call for that prompt. A prompt answered without any
  tool gets no note.
- **Rendered briefs:** `INDEX.md` lists every current record (the session-start list
  shows only the 30 most recent). A retired, superseded or deleted record's file is
  removed by the refresh after the write. If that refresh fails, the write still stands:
  the command says so, a pending mark stays in `.grag/brief/.stale.d/`, and the next
  prompt hook (or `grag brief sync`) finishes it. Each committed write adds its own mark
  file and a sync removes only the marks that existed before it started, so a write that
  lands during a sync, from any process, keeps its mark; no lock is shared with writers,
  and a killed writer or sync leaves marks the next prompt clears. A `.grag/brief/.stale`
  file left by an older grag is still honoured. If even the mark cannot be written, the
  refresh still runs, and if that fails too the warning says to run `grag brief sync`. A running server refreshes the briefs it knows (from
  hook events, the writing checkout, or a database kept in the checkout's `.grag`
  folder) in the background; an MCP write from a checkout it has not seen is picked up
  at that checkout's next session start. Which files grag wrote, and their content, is
  recorded in `.grag/brief/.manifest.json`; grag only overwrites or removes those. If
  you edited a generated file and its record then changes or leaves current memory,
  your version is copied byte for byte to `.grag/brief/_preserved/` (verified before the
  original is replaced, whatever its encoding) and listed in `INDEX.md` instead of being
  lost. A page grag cannot read, back up, rewrite or remove (for example a file another
  program holds open) is left exactly as it is: the other pages still update, `INDEX.md`
  lists it under "Not updated", the command warns, the mark stays and the next refresh
  retries it. Above 10,000 records of one type the index says it may be incomplete
  and nothing is removed on that run.
- **Freshness:** only files the note cites are checked. A change elsewhere can
  still make a note stale without a warning. When a cited file changes after a note
  was shown in a session, the next prompt carries a one-line warning naming the note
  and the file, whatever that prompt is about (the 20 most recently shown notes are
  rechecked), rather than the whole note again.
- **Latency:** each prompt runs the hook, about half a second when it starts Python
  and imports grag. A preview stdlib-only client, `python <site-packages>/grag/hook_lite.py
  --db <database> claude`, sends the event to the running server in one request
  instead (about 170 ms in local tests) and falls back to the full hook when no
  server answers. `init` does not use it yet.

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
