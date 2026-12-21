"""
Notion sync — unit tests (offline, mocked HTTP).

Run: python mcp-server/test_notion_sync.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

import notion_sync as ns
from writer import GitHubWriteError

PASS = 0
FAIL = 0
TOTAL = 0


def test(name: str, condition: bool, detail: str = ""):
    global PASS, FAIL, TOTAL
    TOTAL += 1
    if condition:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        msg = f"  FAIL {name}"
        if detail:
            msg += f" -- {detail}"
        print(msg)


def test_parse_frontmatter():
    print("\n1. Frontmatter parsing")
    fm, body = ns._parse_frontmatter("---\ntitle: Hello\n---\nBody")
    test("simple title", fm.get("title") == "Hello")
    test("body extracted", body == "Body")

    fm2, _ = ns._parse_frontmatter('---\ntitle: "Quoted"\naliases: [A, B]\n---\nx')
    test("quoted title", fm2.get("title") == "Quoted")

    fm3, body3 = ns._parse_frontmatter("no frontmatter")
    test("no fm empty", fm3 == {})
    test("no fm body", body3 == "no frontmatter")


def test_parse_tags():
    print("\n2. Tag / alias parsing")
    test("bracket tags", ns._parse_tags('[ "a", "b" ]') == ["a", "b"])
    test("empty", ns._parse_tags("") == [])
    test("max 12", len(ns._parse_tags(", ".join(f"t{i}" for i in range(20)))) == 12)


def test_rebuild_wiki_file():
    print("\n3. Rebuild wiki file from Notion pull")
    sync = ns.NotionSync(client=MagicMock(), state=ns.SyncState(Path("/tmp/unused.json")))
    existing = "---\ntitle: Old\naliases: [Projects Overview]\ntags: [demo]\ncreated: 2026-01-01\n---\n# Body\n"
    full = sync._rebuild_wiki_file(
        title="Projects",
        tags=["demo"],
        body="# Body\n",
        existing_full=existing,
    )
    test("preserves aliases", "Projects Overview" in full)
    test("has title", 'title: "Projects"' in full)
    test("has body", "# Body" in full)
    test("has updated_at", "updated_at:" in full)

    # Regression: a body that itself starts with a YAML block must not produce
    # stacked frontmatter — this corruption was observed in production when a
    # Notion page body captured full markdown including frontmatter.
    corrupted_body = "---\ntitle: \"MongoDB\"\n---\n# Real body\n"
    full2 = sync._rebuild_wiki_file(
        title="MongoDB",
        tags=["demo"],
        body=corrupted_body,
        existing_full=None,
    )
    test("no stacked frontmatter", full2.count("---") == 2)
    test("real body survives", "# Real body" in full2)

    malformed_body = "---\ntitle: [unclosed\n---\n# Real body\n"
    malformed_full = sync._rebuild_wiki_file(
        title="Recovered",
        tags=["demo"],
        body=malformed_body,
        existing_full=None,
    )
    test("malformed embedded frontmatter not stacked", malformed_full.count("---") == 2)
    test("malformed embedded frontmatter body survives", "# Real body" in malformed_full)
    test("malformed embedded frontmatter removed", "title: [unclosed" not in malformed_full)

    # Quotes and backslashes are meaningful user content, not YAML punctuation
    # to strip. JSON-style double-quoted scalars are valid YAML and preserve both.
    quoted = sync._rebuild_wiki_file(
        title='The "Best" Thing',
        tags=['demo', 'weird"tag'],
        body="body",
        existing_full=None,
    )
    test("title quotes preserved", 'The \\"Best\\" Thing' in quoted or 'The "Best" Thing' in quoted)
    import yaml as _yaml
    quoted_fm = _yaml.safe_load(quoted.split("---", 2)[1])
    test("title round-trips exactly", quoted_fm["title"] == 'The "Best" Thing')
    test("tag quotes round-trip exactly", quoted_fm["tags"] == ['demo', 'weird"tag'])

    backslash = sync._rebuild_wiki_file(
        title="Back \\ slash",
        tags=["demo"],
        body="body",
        existing_full=None,
    )
    backslash_fm = _yaml.safe_load(backslash.split("---", 2)[1])
    test("backslashes round-trip exactly", backslash_fm["title"] == "Back \\ slash")

    created = sync._rebuild_wiki_file(
        title="Created",
        tags=[],
        body="body",
        existing_full='---\ncreated_at: "a: b"\n---\nbody\n',
    )
    created_fm = _yaml.safe_load(created.split("---", 2)[1])
    test("created timestamp scalar round-trips exactly", created_fm["created_at"] == "a: b")


def test_wiki_rel_path(tmp: Path):
    print("\n4. Path helpers")
    wiki = tmp / "wiki" / "projects" / "a.md"
    wiki.parent.mkdir(parents=True)
    wiki.write_text("# x", encoding="utf-8")
    with patch.object(ns, "_REPO_ROOT", tmp), patch.object(ns, "_WIKI_DIR", tmp / "wiki"):
        rel = ns._wiki_rel_path(wiki)
        test("rel path", rel == "wiki/projects/a.md")
        files = ns._iter_wiki_files()
        test("iter wiki", len(files) == 1)

    custom = tmp / "custom-vault"
    custom.mkdir()
    (custom / "projects").mkdir()
    custom_file = custom / "projects" / "a.md"
    custom_file.write_text("# custom\n", encoding="utf-8")
    with patch.object(ns, "_REPO_ROOT", tmp), patch.object(ns, "_WIKI_DIR", custom):
        test(
            "custom vault rel path stays canonical",
            ns._wiki_rel_path(custom_file) == "wiki/projects/a.md",
            ns._wiki_rel_path(custom_file),
        )
        safe = ns._safe_wiki_path("wiki/projects/a.md")
        test(
            "safe wiki path follows custom WIKI_BRAIN_DIR",
            safe == (custom / "projects" / "a.md").resolve(),
            f"resolved {safe}",
        )


def test_sync_state(tmp: Path):
    print("\n5. Sync state persistence")
    state_file = tmp / "notion-sync.json"
    old_db = os.environ.pop("NOTION_DATABASE_ID", None)
    try:
        s = ns.SyncState(state_file)
        s.set_database_id("db-123")
        s.set_page("wiki/a.md", {"notion_page_id": "p1"})
        s2 = ns.SyncState(state_file)
        test("database id", s2.data.get("database_id") == "db-123")
    finally:
        if old_db is not None:
            os.environ["NOTION_DATABASE_ID"] = old_db
    test("page map", s2.get_page("wiki/a.md")["notion_page_id"] == "p1")


async def test_push_skips_unchanged(tmp: Path):
    print("\n6. Push skips unchanged files")
    wiki = tmp / "wiki" / "topics"
    wiki.mkdir(parents=True)
    content = "---\ntitle: T\n---\nbody"
    (wiki / "test.md").write_text(content, encoding="utf-8")
    state_file = tmp / "state.json"
    state = ns.SyncState(state_file)
    rel = "wiki/topics/test.md"
    h = ns._content_hash(content)
    state.set_page(rel, {"notion_page_id": "page-1", "github_hash": h})
    state.set_database_id("db-1")

    mock_client = MagicMock()
    mock_client.update_db_properties = AsyncMock()
    mock_client.replace_markdown = AsyncMock()
    mock_client.query_database = AsyncMock(return_value=[])

    with patch.object(ns, "_REPO_ROOT", tmp), patch.object(ns, "_WIKI_DIR", tmp / "wiki"):
        os.environ["NOTION_DATABASE_ID"] = "db-1"
        sync = ns.NotionSync(client=mock_client, state=state)
        msg = await sync.push_file(rel)
        test("skip unchanged", "skip" in msg)
        test("no notion update", mock_client.replace_markdown.await_count == 0)


async def test_push_resolves_path_from_notion(tmp: Path):
    print("\n7. Push resolves existing Notion page by Path")
    base = tmp / "resolve_case"
    wiki = base / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / "x.md").write_text("---\ntitle: X\n---\nnew content", encoding="utf-8")
    state_file = tmp / "state.json"
    state = ns.SyncState(state_file)
    state.set_database_id("db-1")

    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client.query_database = AsyncMock(return_value=[{
        "id": "existing-page",
        "properties": {
            "Path": {"type": "rich_text", "rich_text": [{"plain_text": "wiki/x.md"}]},
        },
    }])
    mock_client.update_db_properties = AsyncMock()
    mock_client.replace_markdown = AsyncMock()
    mock_client.create_db_page = AsyncMock(return_value="new-page")

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", wiki):
        os.environ["NOTION_DATABASE_ID"] = "db-1"
        sync = ns.NotionSync(client=mock_client, state=state)
        await sync.push_file("wiki/x.md")
        test("indexed from notion", state.get_page("wiki/x.md") is not None)
        test("used update not create", mock_client.replace_markdown.await_count == 1)
        test("no duplicate create", mock_client.create_db_page.await_count == 0)



async def test_push_prefers_custom_vault_over_repo_shadow(tmp: Path):
    print("\n6b. Push resolves canonical paths in the configured vault first")
    base = tmp / "push_shadow_case"
    repo_wiki = base / "wiki" / "topics"
    custom = base / "custom-vault"
    custom_topics = custom / "topics"
    repo_wiki.mkdir(parents=True)
    custom_topics.mkdir(parents=True)
    (repo_wiki / "test.md").write_text("---\ntitle: Repo Shadow\n---\nrepo body\n", encoding="utf-8")
    (custom_topics / "test.md").write_text("---\ntitle: Custom Vault\n---\ncustom body\n", encoding="utf-8")
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")

    mock_client = MagicMock()
    mock_client.query_database = AsyncMock(return_value=[])
    mock_client.create_db_page = AsyncMock(return_value="page-1")
    mock_client.replace_markdown = AsyncMock(return_value=None)

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", custom):
        sync = ns.NotionSync(client=mock_client, state=state)
        result = await sync.push_file("wiki/topics/test.md")

    test("custom vault push succeeds", result.startswith("created"), result)
    pushed = mock_client.replace_markdown.await_args[0][1]
    test("custom vault body pushed", "custom body" in pushed and "repo body" not in pushed, pushed)



def test_pull_conflict_guard():
    print("\n7a. Pull conflict guard decisions")
    local = "---\ntitle: Real\n---\nreal local content\n"
    local_hash = ns._content_hash(local)
    notion_hash = ns._content_hash("# Notion edit\n")
    base_notion = ns._content_hash("# Old Notion\n")

    clean_entry = {"github_hash": local_hash, "notion_hash": base_notion}
    test("clean baseline allows pull", ns.NotionSync._pull_conflict_reason(
        existing_full=local, notion_hash=notion_hash, entry=clean_entry,
    ) is None)
    test("unmapped existing page blocked", "no sync baseline" in ns.NotionSync._pull_conflict_reason(
        existing_full=local, notion_hash=notion_hash, entry={},
    ))
    modified_entry = {"github_hash": ns._content_hash("older local"), "notion_hash": base_notion}
    test("local modification blocked", "local wiki changed" in ns.NotionSync._pull_conflict_reason(
        existing_full=local, notion_hash=base_notion, entry=modified_entry,
    ))
    test("two-sided conflict blocked", "both local wiki and Notion changed" in ns.NotionSync._pull_conflict_reason(
        existing_full=local, notion_hash=notion_hash, entry=modified_entry,
    ))
    test("locally deleted page blocked", "possibly deleted" in ns.NotionSync._pull_conflict_reason(
        existing_full=None, notion_hash=notion_hash, entry=clean_entry,
    ))
    test("explicit overwrite allowed", ns.NotionSync._pull_conflict_reason(
        existing_full=local, notion_hash=notion_hash, entry={}, overwrite=True,
    ) is None)


async def test_pull_does_not_overwrite_unmapped_existing_page(tmp: Path):
    print("\n7b. Pull refuses unmapped existing wiki overwrite")
    base = tmp / "pull_conflict_case"
    wiki = base / "wiki" / "topics"
    wiki.mkdir(parents=True)
    rel = "wiki/topics/existing.md"
    original = "---\ntitle: Real Personal Page\n---\nreal personal content\n"
    (wiki / "existing.md").write_text(original, encoding="utf-8")
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")

    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client._prop_tags = ns.NotionClient._prop_tags
    mock_client.query_database = AsyncMock(return_value=[{
        "id": "n-page",
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": "Demo Page"}]},
            "Path": {"type": "rich_text", "rich_text": [{"plain_text": rel}]},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }])
    mock_client.get_markdown = AsyncMock(return_value="# fictional demo content\n")

    mock_writer = MagicMock()
    mock_writer.update_wiki_page = AsyncMock(return_value={})
    mock_writer.put_file = AsyncMock(return_value={})

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        with patch("writer.get_writer", return_value=mock_writer):
            sync = ns.NotionSync(client=mock_client, state=state)
            results = await sync.pull_all()

    test("conflict reported", any(r.startswith("CONFLICT") and "no sync baseline" in r for r in results), str(results))
    test("writer update not called", mock_writer.update_wiki_page.await_count == 0)
    test("writer create not called", mock_writer.put_file.await_count == 0)
    test("local content unchanged", (wiki / "existing.md").read_text(encoding="utf-8") == original)

async def test_pull_uses_put_file_for_new(tmp: Path):
    print("\n8. Pull creates via put_file with full content")
    base = tmp / "pull_case"
    wiki = base / "wiki" / "topics"
    wiki.mkdir(parents=True)
    state_file = base / "state.json"
    state = ns.SyncState(state_file)
    state.set_database_id("db-1")

    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client._prop_tags = ns.NotionClient._prop_tags
    mock_client.query_database = AsyncMock(return_value=[{
        "id": "n-page",
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": "New Page"}]},
            "Folder": {"type": "rich_text", "rich_text": [{"plain_text": "topics"}]},
            "Path": {"type": "rich_text", "rich_text": [{"plain_text": "wiki/topics/new-page.md"}]},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }])
    mock_client.get_markdown = AsyncMock(return_value="# Hello\n")

    mock_writer = MagicMock()
    mock_writer.update_wiki_page = AsyncMock(side_effect=GitHubWriteError("not found"))
    mock_writer.put_file = AsyncMock(return_value={})

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        with patch("writer.get_writer", return_value=mock_writer):
            sync = ns.NotionSync(client=mock_client, state=state)
            results = await sync.pull_all()
        test("pull succeeded", any("pulled" in r for r in results))
        test("put_file called", mock_writer.put_file.await_count == 1)
        put_content = mock_writer.put_file.await_args[0][1]
        test("full file has frontmatter", put_content.startswith("---"))
        test("full file has body", "# Hello" in put_content)


def _mock_notion_page(rel: str, title: str = "Pulled Page"):
    return {
        "id": "n-page",
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": title}]},
            "Folder": {"type": "rich_text", "rich_text": [{"plain_text": "topics"}]},
            "Path": {"type": "rich_text", "rich_text": [{"plain_text": rel}]},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }


async def test_pull_uses_writer_written_content(tmp: Path):
    print("\n8b. Pull records the writer-transformed GitHub content")
    base = tmp / "pull_applied_case"
    wiki = base / "wiki" / "topics"
    wiki.mkdir(parents=True)
    rel = "wiki/topics/pulled.md"
    original = "---\ntitle: Pulled Page\nword_count: 2\n---\nold body\n"
    (wiki / "pulled.md").write_text(original, encoding="utf-8")
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")
    state.set_page(rel, {
        "notion_page_id": "n-page",
        "github_hash": ns._content_hash(original),
        "notion_hash": ns._content_hash("old body\n"),
    })

    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client._prop_tags = ns.NotionClient._prop_tags
    mock_client.query_database = AsyncMock(return_value=[_mock_notion_page(rel)])
    mock_client.get_markdown = AsyncMock(return_value="# New body\n")

    transformed = "---\ntitle: Pulled Page\nword_count: 3\nupdated_at: 2026-01-01T00:00:00Z\n---\n# New body\n"
    mock_writer = MagicMock()
    mock_writer.update_wiki_page = AsyncMock(return_value={"written_content": transformed})
    mock_writer.put_file = AsyncMock(return_value={})

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        with patch("writer.get_writer", return_value=mock_writer):
            sync = ns.NotionSync(client=mock_client, state=state)
            results = await sync.pull_all()

    test("pull with transformed content succeeds", any("pulled" in r for r in results), str(results))
    test("local file mirrors writer-applied GitHub content", (wiki / "pulled.md").read_text(encoding="utf-8") == transformed)
    entry = state.get_page(rel) or {}
    test("state github hash mirrors writer-applied content", entry.get("github_hash") == ns._content_hash(transformed))


async def test_pull_skips_unchanged_even_when_writer_enriches_frontmatter(tmp: Path):
    print("\n8c. Pull skip compares the real local baseline, not predictive frontmatter")
    base = tmp / "pull_skip_case"
    wiki = base / "wiki" / "topics"
    wiki.mkdir(parents=True)
    rel = "wiki/topics/pulled.md"
    body = "# Same body\n"
    enriched = "---\ntitle: Pulled Page\nword_count: 3\nsummary: Same body\n---\n# Same body\n"
    (wiki / "pulled.md").write_text(enriched, encoding="utf-8")
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")
    state.set_page(rel, {
        "notion_page_id": "n-page",
        "github_hash": ns._content_hash(enriched),
        "notion_hash": ns._content_hash(body),
    })

    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client._prop_tags = ns.NotionClient._prop_tags
    mock_client.query_database = AsyncMock(return_value=[_mock_notion_page(rel)])
    mock_client.get_markdown = AsyncMock(return_value=body)

    mock_writer = MagicMock()
    mock_writer.update_wiki_page = AsyncMock(return_value={})
    mock_writer.put_file = AsyncMock(return_value={})

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        with patch("writer.get_writer", return_value=mock_writer):
            sync = ns.NotionSync(client=mock_client, state=state)
            results = await sync.pull_all()

    test("unchanged pull skips", any("skip" in r and "unchanged" in r for r in results), str(results))
    test("unchanged pull does not write GitHub", mock_writer.update_wiki_page.await_count == 0 and mock_writer.put_file.await_count == 0)



async def test_pull_rejects_unsafe_paths(tmp: Path):
    print("\n9. Pull rejects unsafe Notion Path values")
    base = tmp / "pull_unsafe"
    (base / "wiki").mkdir(parents=True)
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")

    bad_paths = [
        "wiki/../../evil.md",
        "wiki/../evil.md",
        "/etc/evil.md",
        "../evil.md",
        "evil.md",
        "wiki/x.md\n",
        "wiki/x.txt",
        "wiki/UPPER.md",
        "mcp-server/server.md",
    ]
    mock_client = MagicMock()
    mock_client._prop_text = ns.NotionClient._prop_text
    mock_client._prop_tags = ns.NotionClient._prop_tags
    mock_client.query_database = AsyncMock(return_value=[
        {
            "id": f"n-{i}",
            "properties": {
                "Name": {"type": "title", "title": [{"plain_text": "Evil"}]},
                "Path": {"type": "rich_text", "rich_text": [{"plain_text": p}]},
                "Tags": {"type": "multi_select", "multi_select": []},
            },
        }
        for i, p in enumerate(bad_paths)
    ])
    mock_client.get_markdown = AsyncMock(return_value="pwned\n")

    mock_writer = MagicMock()
    mock_writer.update_wiki_page = AsyncMock(side_effect=GitHubWriteError("not found"))
    mock_writer.put_file = AsyncMock(return_value={})

    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        with patch("writer.get_writer", return_value=mock_writer):
            sync = ns.NotionSync(client=mock_client, state=state)
            results = await sync.pull_all()
    test("all unsafe paths rejected", len(results) == len(bad_paths)
         and all(r.startswith("ERROR") for r in results), str(results))
    test("no GitHub update", mock_writer.update_wiki_page.await_count == 0)
    test("no GitHub put_file", mock_writer.put_file.await_count == 0)
    test("no Notion body fetched", mock_client.get_markdown.await_count == 0)
    test("nothing written outside wiki", not (tmp / "evil.md").exists() and not (base / "evil.md").exists())
    test("no state recorded", not any(p in state.data.get("pages", {}) for p in bad_paths))


async def test_push_rejects_outside_wiki(tmp: Path):
    print("\n10. Push rejects paths outside wiki/")
    base = tmp / "push_unsafe"
    (base / "wiki").mkdir(parents=True)
    (base / "secret.md").write_text("secret", encoding="utf-8")
    state = ns.SyncState(base / "state.json")
    state.set_database_id("db-1")
    mock_client = MagicMock()
    mock_client.create_db_page = AsyncMock(return_value="p")
    with patch.object(ns, "_REPO_ROOT", base), patch.object(ns, "_WIKI_DIR", base / "wiki"):
        sync = ns.NotionSync(client=mock_client, state=state)
        try:
            await sync.push_file("wiki/../secret.md")
            rejected = False
        except ns.NotionSyncError:
            rejected = True
    test("push of wiki/../secret.md rejected", rejected)
    test("no Notion page created", mock_client.create_db_page.await_count == 0)


async def test_notion_client_retries_429():
    print("\n11. Notion client retries on 429")
    client = ns.NotionClient("test-token")
    calls = {"n": 0}

    async def fake_request(method, path, **kwargs):
        calls["n"] += 1
        mock_resp = MagicMock()
        if calls["n"] == 1:
            mock_resp.status_code = 429
            mock_resp.text = "rate limited"
            return mock_resp
        mock_resp.status_code = 200
        mock_resp.text = '{"object":"list","results":[]}'
        mock_resp.json.return_value = {"object": "list", "results": []}
        return mock_resp

    with patch("httpx.AsyncClient") as mock_cls:
        inst = mock_cls.return_value.__aenter__.return_value
        inst.request = AsyncMock(side_effect=fake_request)
        with patch("asyncio.sleep", AsyncMock()):
            data = await client._request("POST", "/search", json_body={})
            test("retry succeeded", data.get("results") == [])
            test("two attempts", calls["n"] == 2)


def test_resolve_api_base():
    r = ns._resolve_api_base
    default = ns._DEFAULT_NOTION_API_BASE
    test("api base: unset -> official", r(None) == default and r("") == default)
    test("api base: official allowed", r("https://api.notion.com/v1/") == "https://api.notion.com/v1")
    test("api base: 127.0.0.1 mock allowed", r("http://127.0.0.1:8731") == "http://127.0.0.1:8731")
    test("api base: localhost mock allowed", r("http://localhost:9000/v1") == "http://localhost:9000/v1")
    test("api base: [::1] mock allowed", r("http://[::1]:9000") == "http://[::1]:9000")
    for bad in (
        "https://evil.example.com/v1",
        "http://api.notion.com/v1",
        "https://api.notion.com.evil.com/v1",
        "http://127.0.0.1@evil.com/",
        "http://user:pw@localhost:1/",
        "http://localhost.evil.com/",
        "ftp://localhost/",
        "http://[bad",
    ):
        test(f"api base: rejects {bad}", r(bad) == default)


def main() -> bool:
    print("=" * 60)
    print(" Notion Sync — Unit Tests")
    print("=" * 60)

    test_parse_frontmatter()
    test_parse_tags()

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_rebuild_wiki_file()
        test_wiki_rel_path(tmp)
        test_sync_state(tmp)
        asyncio.run(test_push_skips_unchanged(tmp))
        asyncio.run(test_push_resolves_path_from_notion(tmp))
        asyncio.run(test_push_prefers_custom_vault_over_repo_shadow(tmp))
        test_pull_conflict_guard()
        asyncio.run(test_pull_does_not_overwrite_unmapped_existing_page(tmp))
        asyncio.run(test_pull_uses_put_file_for_new(tmp))
        asyncio.run(test_pull_uses_writer_written_content(tmp))
        asyncio.run(test_pull_skips_unchanged_even_when_writer_enriches_frontmatter(tmp))
        asyncio.run(test_pull_rejects_unsafe_paths(tmp))
        asyncio.run(test_push_rejects_outside_wiki(tmp))

    asyncio.run(test_notion_client_retries_429())
    test_resolve_api_base()

    # Empty WIKI_BRAIN_DIR is what .env.example ships. In notion_sync the same
    # blank-as-cwd trap fixed in server.py would scan the repository instead of
    # the vault; verify module boot resolution directly in a fresh interpreter.
    import subprocess as _sp
    import sys as _sys
    boot = _sp.run(
        [_sys.executable, "-c",
         "import os,sys; sys.path.insert(0,'mcp-server'); os.environ['WIKI_BRAIN_DIR']=''; "
         "import importlib.util; spec=importlib.util.spec_from_file_location('ns','mcp-server/notion_sync.py'); "
         "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print('RESOLVED:'+str(m._WIKI_DIR))"],
        capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    resolved = next((l[len("RESOLVED:"):] for l in boot.stdout.splitlines() if l.startswith("RESOLVED:")), "")
    test(
        "empty WIKI_BRAIN_DIR in notion sync falls back to repo vault",
        resolved.endswith("/wiki") or resolved.endswith("\\wiki"),
        f"resolved to {resolved!r}; stderr: {boot.stderr[-200:]}",
    )

    # .env must be loaded before module-level WIKI_BRAIN_DIR resolution. Use a
    # temporary copy because _REPO_ROOT is derived from the module location.
    import shutil as _shutil
    with tempfile.TemporaryDirectory() as env_td:
        env_root = Path(env_td)
        (env_root / "mcp-server").mkdir()
        custom_wiki = env_root / "custom-vault"
        custom_wiki.mkdir()
        _shutil.copy(Path(__file__).parent / "notion_sync.py", env_root / "mcp-server" / "notion_sync.py")
        (env_root / ".env").write_text(f"WIKI_BRAIN_DIR={custom_wiki}\n", encoding="utf-8")
        child_env = os.environ.copy()
        child_env.pop("WIKI_BRAIN_DIR", None)
        env_boot = _sp.run(
            [_sys.executable, "-c",
             "import sys; sys.path.insert(0,'mcp-server'); import importlib.util; "
             "spec=importlib.util.spec_from_file_location('ns','mcp-server/notion_sync.py'); "
             "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print('RESOLVED:'+str(m._WIKI_DIR))"],
            capture_output=True, text=True, cwd=env_root, env=child_env,
        )
        env_resolved = next((l[len("RESOLVED:"):] for l in env_boot.stdout.splitlines() if l.startswith("RESOLVED:")), "")
        test(
            ".env custom WIKI_BRAIN_DIR is honored at module import",
            env_resolved == str(custom_wiki),
            f"resolved to {env_resolved!r}, expected {str(custom_wiki)!r}; stderr: {env_boot.stderr[-200:]}",
        )

    # dry-run discipline: plans without mutations, real runs mutate, reruns skip
    async def test_dry_run(tmp2):
        wiki = tmp2 / "wiki"
        wiki.mkdir()
        (wiki / "page-a.md").write_text("---\ntitle: Page A\n---\ncontent A\n")
        old_wiki, old_root = ns._WIKI_DIR, ns._REPO_ROOT
        ns._WIKI_DIR, ns._REPO_ROOT = wiki, tmp2
        try:
            client = MagicMock()
            client.query_database = AsyncMock(return_value=[])
            client.create_db_page = AsyncMock(return_value="new-id")
            client.update_db_properties = AsyncMock()
            client.replace_markdown = AsyncMock()
            state = ns.SyncState(tmp2 / "state.json")
            state.set_database_id("db-1")
            sync = ns.NotionSync(client=client, state=state)

            plan = await sync.push_all(dry_run=True)
            test("dry run plans creates", any("plan create" in p for p in plan), repr(plan))
            test("dry run zero mutations", client.create_db_page.call_count == 0 and client.replace_markdown.call_count == 0)
            real = await sync.push_all(dry_run=False)
            test("real run mutates", client.create_db_page.call_count == 1)
            rerun = await sync.push_all(dry_run=False)
            test("rerun skips unchanged", any("skip" in r for r in rerun), repr(rerun))
        finally:
            ns._WIKI_DIR, ns._REPO_ROOT = old_wiki, old_root

    with tempfile.TemporaryDirectory() as tdry:
        asyncio.run(test_dry_run(Path(tdry)))

    # -- deletion propagation: the destructive path, previously untested --
    print("\n16. Deletion propagation")
    async def test_delete():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            client = MagicMock()
            client.archive_page = AsyncMock()
            state = ns.SyncState(tmp / "state.json")
            state.set_database_id("db-1")
            state.set_page("wiki/topics/x.md", {"notion_page_id": "page-abc"})
            sync = ns.NotionSync(client=client, state=state)
            sync._path_index = {"wiki/topics/x.md": "page-abc"}
            async def noop():
                return None
            sync._ensure_path_index = noop

            r = await sync.delete_file("topics/x.md")
            test("delete archives the notion page", client.archive_page.call_count == 1)
            test("delete targets the right page id", client.archive_page.call_args[0][0] == "page-abc")
            test("delete confirms in result", "archived" in r)
            test("delete drops state mapping", state.get_page("wiki/topics/x.md") is None or not state.get_page("wiki/topics/x.md"))

            # unmapped file: skip, never archives anything
            client.archive_page.reset_mock()
            r2 = await sync.delete_file("wiki/topics/never-mapped.md")
            test("unmapped delete skips archiving", client.archive_page.call_count == 0)
            test("unmapped delete reports skip", "skip" in r2)

            # wiki/ prefix normalization: bare rel and wiki/-prefixed rel are the same file
            state.set_page("wiki/topics/y.md", {"notion_page_id": "page-y"})
            sync._path_index = {"wiki/topics/y.md": "page-y"}
            r3 = await sync.delete_file("topics/y.md")
            test("prefix normalization archives correctly", client.archive_page.call_args[0][0] == "page-y")
    asyncio.run(test_delete())

    print(f"\n{'=' * 60}")
    print(f" Results: {PASS}/{TOTAL} passed, {FAIL} failed")
    print("=" * 60)
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
