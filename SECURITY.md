# Security policy

## Supported versions

grag is pre-1.0. Security fixes go into the latest release only.

| Version | Supported |
| ------- | --------- |
| 0.13.x  | Yes       |
| < 0.13  | No        |

## Reporting a vulnerability

**Do not open a public issue, discussion or pull request for a vulnerability.**

Report it privately through GitHub:
[Security → Report a vulnerability](https://github.com/Krokz/grag/security/advisories/new).
Only you and the maintainer can see the report, and the discussion and any fix
stay in that private advisory until it is published.

Please include:

- the grag version (`grag --version`) and how you installed it (pip, pipx, source);
- your OS and Python version;
- what an attacker can do, and what they need first (local account, network access, a crafted file or repository);
- steps or a proof of concept that reproduces it;
- the output of `grag doctor --json` if it is relevant. Remove paths or names you don't want to share.

grag is maintained by one person, so responses are best effort. You will get a
reply in the advisory, and you will be credited in it when the fix is released
unless you ask not to be.

## Scope

grag is a local-first tool. These are its intended security boundaries:

- `grag serve` and `grag mcp` bind to `127.0.0.1` by default and check the HTTP
  `Host` header. Binding to a non-loopback address requires `GRAG_API_TOKEN`,
  which clients then send as `Authorization: Bearer <token>`.
- On macOS and Linux, the database file and its WAL are readable only by their
  owner, and a database directory that grag creates is owner-only too.
- Code and document ingestion reads the files you point it at and does not run them.

In scope, for example:

- reaching the REST API, the MCP endpoint or the web UI from another machine or
  user without the token;
- a crafted repository, document or database that makes grag run code, write
  outside its intended paths or disclose other files;
- injection through query parameters or graph content that escapes grag's own
  validation.

Out of scope:

- anything that requires the attacker to already control your user account or
  your grag database file;
- running grag on a non-loopback address without `GRAG_API_TOKEN` after it
  refuses, or over plain HTTP across an untrusted network;
- vulnerabilities in dependencies (LadybugDB, fastembed, tree-sitter grammars and
  others) that grag does not make worse. Report those upstream; a report is still
  welcome if grag should pin or work around a version;
- what an AI agent does with the content it reads from your graph. That is up to
  the agent and its permissions.
