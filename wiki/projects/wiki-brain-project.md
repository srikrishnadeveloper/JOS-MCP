---
title: Wiki Brain
aliases: [wiki brain project, mcp wiki, how the search works, search ranking, retrieval]
tags: [project, python, mcp, demo]
created: 2026-06-08
updated: 2026-06-08
---

# Wiki Brain

Demo project page — the personal knowledge MCP server this very vault demonstrates.

## What it does

Indexes a folder of markdown pages and exposes them to AI clients (Cursor, Claude Desktop, ChatGPT) over MCP. Search is relevance-ranked with typo tolerance, question-type awareness, and deterministic ordering.

## Stack

| Layer | Technology |
|-------|------------|
| Server | [[python]] + FastMCP |
| Storage | Plain markdown — the filesystem is the database |
| Sync | Optional GitHub-backed writes, optional Notion mirror |

## Why it exists

AI assistants forget everything between sessions. A curated wiki they can search turns scattered notes into compounding memory — see [[career-goals|Career Goals]] for why that matters to Alex.

Related: [[projects-index|All Projects]], [[task-tracker|Task Tracker]]
