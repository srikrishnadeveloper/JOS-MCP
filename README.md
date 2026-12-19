# Wiki Brain

**Turn a folder of markdown into an AI-queryable personal knowledge base.**

Wiki Brain is an [MCP](https://modelcontextprotocol.io/) server that indexes your wiki, searches it, redacts secrets on every response, and optionally writes back via GitHub. Connect it to **Cursor**, **Claude Desktop**, or **ChatGPT** (via Render).

```
┌──────────────┐     ┌─────────────────┐     ┌─────────────┐
│  AI Client   │────▶│  Wiki Brain MCP │────▶│  wiki/*.md  │
│ Cursor/ChatGPT│◀───│  search · read  │◀───│  wikilinks  │
└──────────────┘     │  search · write │     └─────────────┘
                     └─────────────────┘
```

## Features

- **Unicode-aware relevance-ranked search** — Tamil/non-Latin/accented tokenization, IDF weighting (rare terms dominate), prefix expansion ("run" finds "running"), typo tolerance (a total-miss token like "prefrences" still finds the page, exact matches never diluted), question-type awareness ("who" questions prefer people), length-normalized phrase matching (big aggregate pages can't drown out focused ones), curated-alias boosting, deterministic tiebreaks (identical results across restarts — verified across hash seeds). Results carry line numbers for jumping straight to the match. Search quality is gate-kept by a curated eval plus generative invariants over every alias and link anchor in the vault — CI fails if retrieval regresses
- **Line-windowed reading** — `read_page` supports `offset`/`limit` pagination with exact `next_offset` resume hints, so even 400 KB pages are navigable in clean chunks
- Page read by name, title, or alias — aliases also rank in search as curated synonyms
- **Time travel** — `page_history`, `read_page_version`, `page_diff` expose the vault's git history through the tools
- **Structure navigation** — backlinks, `list_tags`/`pages_by_tag`, `get_graph` export, `suggest_links` for unlinked mentions, `recent_changes` for session orientation
- Privacy redaction (`sanitize.py`) — labeled and common unlabeled passwords/tokens/IDs masked on output; private pages are excluded from listings, search, metadata aggregates, direct reads, graph/navigation surfaces, and time-travel reads
- Optional **GitHub-backed writes** for cloud deploy (Render) — atomic renames rewrite inbound wikilinks in the same commit, delete protection blocks removing linked-to pages
- Folder management (`create_folder`, `delete_folder`, `rename_folder`)

## Quick start (local)

### Requirements

- Python 3.12+
- Git (optional, for write tools)

### Install

**Windows:**

```powershell
git clone https://github.com/srikrishnadeveloper/JOS-MCP.git wiki-brain
cd wiki-brain
.\scripts\install.ps1
```

**macOS / Linux:**

```bash
git clone https://github.com/srikrishnadeveloper/JOS-MCP.git wiki-brain
cd wiki-brain
chmod +x scripts/*.sh
./scripts/install.sh
```

### Connect to Cursor

Copy `examples/mcp-cursor.json` into your Cursor MCP config (`.cursor/mcp.json` or project `.vscode/mcp.json`). Replace `REPLACE_WITH_ABSOLUTE_PATH` with your clone path.

Or merge this block:

```json
{
  "mcpServers": {
    "wiki-brain": {
      "type": "stdio",
      "command": "python",
      "args": ["C:/path/to/wiki-brain/mcp-server/server.py"],
      "env": {
        "WIKI_BRAIN_DIR": "C:/path/to/wiki-brain/wiki"
      }
    }
  }
}
```

Restart Cursor. Ask: *"Search my wiki for task tracker"*.

### Connect to Claude Desktop

Add the block from `examples/mcp-claude-desktop.json` to:

- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

## Configuration

Copy `.env.example` → `.env`:

| Variable | Required | Description |
|----------|----------|-------------|
| `WIKI_BRAIN_DIR` | No | Defaults to `./wiki` |
| `GITHUB_TOKEN` | For writes | Fine-grained PAT — see [docs/GITHUB.md](docs/GITHUB.md) |
| `GITHUB_REPO` | For writes | `owner/repo` e.g. `you/wiki-brain` |
| `GITHUB_BRANCH` | No | Override only — the real default branch is auto-detected |
| `MCP_API_KEY` | Cloud only | Bearer token for Render / ChatGPT |
| `MCP_ALLOW_QUERY_TOKEN` | No | `1` to also accept `?token=` URL auth (off by default; leaks key into logs) |
| `MCP_TRANSPORT` | No | `stdio` (local) or `streamable-http` (cloud) |

**Never commit `.env` or put your PAT in `git remote` URLs.**

## Deploy to Render + ChatGPT

1. Fork this repo
2. Deploy with [Render Blueprint](docs/RENDER.md) (`render.yaml`)
3. Set `MCP_API_KEY` and optional `GITHUB_*` vars
4. Connect ChatGPT — [docs/CHATGPT.md](docs/CHATGPT.md)

Contributors: security/bug remediation status lives in [docs/ISSUES_TRACKER.md](docs/ISSUES_TRACKER.md).

## Project structure

```
wiki-brain/
├── mcp-server/          # MCP server (Python)
│   ├── server.py        # Entry point + WikiEngine
│   ├── writer.py        # GitHub Contents API
│   └── sanitize.py      # Output redaction
├── wiki/                # Demo markdown vault (replace with yours)
├── scripts/             # install.ps1, start.ps1, install.sh, start.sh
├── docs/                # GITHUB.md, CHATGPT.md, RENDER.md, ISSUES_TRACKER.md
├── examples/            # MCP config templates
├── CLAUDE.md            # Agent wiki maintenance schema
├── Dockerfile
└── render.yaml
```

## Bring your own wiki

1. Replace `wiki/` with your markdown files (or start fresh)
2. Use `[[wikilinks]]` and YAML frontmatter — see `CLAUDE.md`
3. Keep sensitive exports in `raw/` (gitignored) — synthesize into wiki pages, don't commit raw dumps
4. Point `WIKI_BRAIN_DIR` at your vault


## Wiki health

`mcp-server/wiki_health.py` checks markdown structural integrity offline: malformed or duplicate frontmatter, broken/escaped wikilinks, ambiguous duplicate stems, demo-content residue, and orphan pages.

```bash
python mcp-server/wiki_health.py wiki
python mcp-server/test_wiki_health.py
```

## Tests

```bash
python mcp-server/test_server.py
```

## MCP tools

| Read | Write |
|------|-------|
| `search` | `create_folder` |
| `grep_wiki` (exact/regex) | |
| `fetch` | `create_page` |
| `read_page` | `update_page` |
| `read_pages` (batch) | `append_to_page` |
| `get_backlinks` | `replace_section` |
| `get_status` | `remove_lines` |
| | `edit_lines` (surgical swap) |
| `list_pages` | `delete_page` |
| `list_folders` | `delete_folder` |
| `get_people` | `rename_page` |
| `get_stats` | `rename_folder` |
| `list_tags` | `move_page` |
| `pages_by_tag` | `write_pages` (atomic batch) |
| `recent_changes` | `ingest_url` (web → cited source page) |
| `suggest_links` | `update_page_meta` (tags/aliases/title) |
| `page_history` (git time-travel) | |
| `read_page_version` | |
| `page_diff` | |
| `get_graph` | |
| `open_questions` | |
| `wiki_health_check` | `refresh_wiki` (pull latest from GitHub) |

Resources: `wiki://index`, `wiki://status`, and `wiki://page/{name}` — any page
addressable as a first-class MCP resource. Prompts: schema-conformant page
creation, source ingest, maintenance, citation-grounded QA, Notion sync.

Write integrity: folder renames/deletes and page renames are **atomic** (one
commit — a failure mid-way never leaves the wiki split). Renaming a page
rewrites inbound `[[wikilinks]]` in the same commit; deleting a linked page
requires `force`. Empty or drastically shrinking writes are refused.

Ambiguous-write recovery: when a write's response is lost to a network failure
or conflict, the write may still have landed server-side — reporting failure
then silently diverges memory from GitHub while telling the user it failed.
The writer verifies content-exact presence (or absence, for deletes) through
replica lag and recovers landed writes as success; genuine conflicts still
raise. A freshness floor protects reads immediately after writes from hitting
pre-write replicas. The whole write path is verified daily in CI by a
credentialed wire round-trip against the live GitHub API (create → update →
append → rename → meta → delete across every tool surface), isolated to a
scratch branch so probes never touch real content.

Time-travel: the wiki is git-backed, so `page_history` lists a page's commits
`read_page_version` reads it at any commit, and `page_diff` shows exactly what changed — agents can answer "what did
this say before" and "when did this change" precisely.

`search` + `fetch` are the [OpenAI MCP connector pair](docs/CHATGPT.md): ChatGPT
calls `search(query)` to find pages, then `fetch(id)` to read a page's full
markdown so it can display and cite it.

**Notion mirror (optional):** `notion_sync_push`, `notion_sync_pull`,
`notion_sync_status`. When `NOTION_TOKEN` + `NOTION_DATABASE_ID` are set, every
`create_page` / `update_page` / `append_to_page` is automatically mirrored into
a Notion database — so a page ChatGPT creates shows up in Notion too. See
[docs/NOTION.md](docs/NOTION.md).

## License

MIT — see [LICENSE](LICENSE).

## Docs

- **[Learn the codebase](docs/LEARNING.md)** — start here if you're new
- [GitHub PAT setup](docs/GITHUB.md)
- [ChatGPT connector](docs/CHATGPT.md)
- [Notion sync](docs/NOTION.md)
- [Render deploy](docs/RENDER.md)
- [Issue tracker](docs/ISSUES_TRACKER.md)
- [Security policy](SECURITY.md)
