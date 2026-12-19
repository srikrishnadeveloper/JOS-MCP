---
title: Python
tags: [python, topic, demo]
aliases: [python programming, python notes, running python code]
created: 2026-06-08
updated: 2026-06-08
---

# Python

Fictional demo notes on [[profile|Alex Dev]]'s most-used language.

## Used in

- Wiki Brain MCP server (`mcp-server/server.py`) — async FastMCP over stdio and streamable HTTP
- Data scripts and automation — small resumable batches over clever one-shots

## Libraries

- `mcp` — Model Context Protocol server primitives
- `httpx` — async HTTP for the GitHub API; transport errors are the norm, not the exception, so every call is retried
- `pyyaml` — frontmatter parsing for wiki pages

## Hard-won habits

- `str.strip(" chars")` strips a character SET, not a suffix — the classic source of mangled filenames
- Never trust a green test run until you have checked the test is non-vacuous — assert the thing, not the absence of an exception
- Replicas lag. Any read-after-write through eventually consistent infrastructure needs a freshness floor

## Learning

Alex started with [[courses|introductory coursework]] and mostly learned by shipping — see [[task-tracker]] for the first full-stack project.
