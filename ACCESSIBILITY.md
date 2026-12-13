# Accessibility

grag should be usable with a screen reader, a magnifier, high-contrast or
no-color terminals, and keyboard-only input. This page says what works today and
where the gaps are. grag has not had a formal accessibility audit and does not
claim conformance with WCAG or any other standard.

## Command line

- Output is plain text. `grag status` uses color only when writing to a
  terminal whose `TERM` isn't `dumb`. `NO_COLOR` always turns color off, and
  `FORCE_COLOR` turns it on, even when output is redirected.
- Status markers (✓, ⚠) always come with words, so color and symbols are never
  the only signal.
- `grag status`, `grag doctor` and the retrieval commands accept `--json`, for
  screen readers that handle structured text better, or for scripts that reformat it.

## MCP tools and REST API

The REST API returns JSON. MCP tools return plain text or JSON, and their
errors carry stable codes. Neither relies on visual layout, so assistive tools
and agents can read the results directly.

## Web UI

- Search and the query console accept keyboard input.
- Some controls carry ARIA labels and roles. Not every control has been checked
  with a screen reader.
- **Known gap:** the graph view is drawn on a canvas. Screen readers can't read it,
  and its nodes can't be reached with the keyboard. The same nodes,
  relationships and search results are available through the CLI, the REST API
  and the MCP tools.

## Documentation

The [documentation site](https://krokz.github.io/grag/) is built with MkDocs and
the Material theme. Its diagrams are Mermaid, so their labels are text in the
page, not images.

## Reporting a problem

If something in grag is hard or impossible to use with your setup, open an
[accessibility issue](https://github.com/Krokz/grag/issues/new?template=accessibility.yml).
Accessibility problems are treated as bugs.
