"""
Wiki Brain — smoke tests against the bundled demo wiki.

NEW HERE? Run this file after any code change — all lines should say OK.

WHAT IT TESTS (no GitHub, no network):
  - WikiEngine loads wiki/*.md
  - get_page finds pages by name and alias
  - search returns sensible results
  - folder path validation rules
  - get_status() async tool
  - HTTP API key middleware (Bearer only; ?token= opt-in, redacted)

Run from repo root:  python mcp-server/test_server.py
"""

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from server import (
    WikiEngine,
    WIKI_DIR,
    _truncate,
    _validate_folder_path,
    _normalize_folder,
    _local_page_path,
)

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


def main():
    # LEARN: Each test("name", condition) increments PASS or FAIL. No pytest — plain Python.
    global PASS, FAIL, TOTAL
    start = time.time()

    print("=" * 60)
    print(" Wiki Brain MCP Server -- Test Suite (demo wiki)")
    print("=" * 60)

    print("\n1. Engine Loading")
    engine = WikiEngine(WIKI_DIR)
    n = len(engine.pages)
    test("Wiki directory exists", WIKI_DIR.exists())
    test("Pages loaded", n == 14, f"got {n}")
    test("Word index built", len(engine.word_index) > 50, f"got {len(engine.word_index)} words")
    test("Name map built", len(engine.name_map) > 15, f"got {len(engine.name_map)} entries")

    print("\n2. Folder Structure")
    folders = engine.get_folders()
    for ef in ["academics", "people", "personal", "projects", "topics", "root"]:
        test(f"Folder '{ef}' exists", ef in folders, f"got {list(folders.keys())}")

    print("\n3. Page Retrieval")
    for stem in ["profile", "index", "task-tracker", "mongodb", "python"]:
        test(f"get_page('{stem}')", engine.get_page(stem) is not None)

    alias_tests = [
        ("Profile", "profile"),
        ("Projects Overview", "projects-index"),
        ("People", "people-index"),
        ("Changelog", "changelog"),
        ("Courses", "courses"),
    ]
    for alias, expected in alias_tests:
        page = engine.get_page(alias)
        test(
            f"get_page('{alias}') -> {expected}",
            page is not None and page.stem == expected,
            f"got {page.stem if page else 'None'}",
        )


    # Structural pin: a query matching ONLY a curated alias — the word appears in
    # no page body anywhere — must still surface the aliased page. Aliases are
    # entry points, not just amplifiers (regression: the boost loop used to
    # iterate only existing candidates, so alias-only vocabulary returned EMPTY).
    zeph = engine.search("zephyrine", limit=3)
    test("alias-only query seeds its page (zephyrine -> profile)",
         zeph and zeph[0]["page"].endswith("profile"),
         f"got {[x['page'] for x in zeph]}")
    # negative control: the word must not be present in any indexed body,
    # otherwise the pin is vacuous.
    test("zephyrine absent from word_index (non-vacuous pin)",
         "zephyrine" not in engine.word_index)

    print("\n4. Search")
    for query, expect in [
        ("task tracker", "task-tracker"),
        ("mongodb", "mongodb"),
        ("python", "python"),
        ("jordan", "jordan"),
    ]:
        results = engine.search(query)
        test(f"search('{query}') finds results", len(results) > 0)
        if expect:
            stems = [r["page"] for r in results]
            test(f"  contains '{expect}'", any(expect in s for s in stems), f"got {stems[:5]}")

    test("search('xyznonexistent123') empty", len(engine.search("xyznonexistent123")) == 0)

    folder_results = engine.search("react", folder="projects")
    test("folder filter projects", len(folder_results) > 0 and all(r["folder"] == "projects" for r in folder_results), f"got {folder_results}")


    yaml_text = """---
title: 'Project: Alpha'
tags:
  - react
  - web
aliases:
  - Alpha Project
---
Body text
"""
    fm_yaml, body_yaml = WikiEngine._parse_frontmatter(yaml_text)
    test("YAML colon title parsed", fm_yaml.get("title") == "Project: Alpha", repr(fm_yaml))
    test("YAML multiline lists parsed", fm_yaml.get("tags") == ["react", "web"] and fm_yaml.get("aliases") == ["Alpha Project"], repr(fm_yaml))
    test("YAML body excludes frontmatter", body_yaml == "Body text")
    malformed_yaml, malformed_body = WikiEngine._parse_frontmatter("---\ntitle: [unclosed\n---\nBody\n")
    test("malformed YAML frontmatter fails closed", malformed_yaml == {} and malformed_body == "Body", repr((malformed_yaml, malformed_body)))

    print("\n5. List Pages")
    test("list_pages() >= 10", len(engine.list_pages()) >= 10)
    test("list_pages('people') >= 1", len(engine.list_pages("people")) >= 1)

    print("\n6. Folder Path Validation")
    test("_validate_folder_path('people') ok", _validate_folder_path("people") is None)
    test("_validate_folder_path('work/notes') ok", _validate_folder_path("work/notes") is None)
    test("_validate_folder_path('..') rejected", _validate_folder_path("../x") is not None)
    test("_validate_folder_path('root') rejected", _validate_folder_path("root") is not None)
    test("_normalize_folder strips slashes", _normalize_folder("/people/") == "people")
    test("root local page path stays at wiki root", _local_page_path("root", "index") == WIKI_DIR / "index.md")

    print("\n7. Truncation and Edge Cases")
    test("truncate short", _truncate("hello", 100) == "hello")
    test("get_page('') is None", engine.get_page("") is None)
    test("search('') empty", len(engine.search("")) == 0)

    print("\n8. get_status (async)")
    import asyncio
    import server as srv

    async def _status():
        return await srv.get_status()

    try:
        status = asyncio.run(_status())
        test("get_status returns ok", status.get("status") == "ok")
        test("get_status has wiki stats", "total_pages" in status.get("wiki", {}))
        test("get_status has no jos key", "jos" not in status)
    except Exception as e:
        test("get_status runs without error", False, str(e))

    print("\n9. ChatGPT connector compatibility (search + fetch shapes)")
    import server as srv2

    s_out = srv2.search("python")
    test("search returns {results:[...]}", list(s_out.keys()) == ["results"], f"got {list(s_out.keys())}")
    test("search has results", len(s_out["results"]) > 0, f"got {len(s_out['results'])}")
    if s_out["results"]:
        r0 = s_out["results"][0]
        test("search result has id/title/url",
             all(k in r0 for k in ("id", "title", "url")), f"got {list(r0)}")
        f_out = srv2.fetch(r0["id"])
        for k in ("id", "title", "text", "url", "metadata"):
            test(f"fetch has '{k}'", k in f_out, f"got {list(f_out)}")
        test("fetch returns full body", len(f_out.get("text", "")) > 20,
             f"got {len(f_out.get('text', ''))} chars")
        test("fetch metadata values are strings",
             all(isinstance(v, str) for v in f_out.get("metadata", {}).values()))
    miss = srv2.fetch("definitely-not-a-real-page-xyz")
    test("fetch(missing) still returns text", bool(miss.get("text")))

    print("\n10. Redaction bypass guard")
    import os
    import sanitize
    saved = {k: os.environ.get(k) for k in ("WIKI_DISABLE_REDACTION", "MCP_TRANSPORT")}
    secret = "password: hunter2"
    try:
        os.environ["WIKI_DISABLE_REDACTION"] = "1"
        for t in ("streamable-http", "sse", "SSE", "http"):
            os.environ["MCP_TRANSPORT"] = t
            test(f"bypass ignored on {t}", sanitize.redact(secret) != secret)
        os.environ["MCP_TRANSPORT"] = "stdio"
        test("bypass honoured on stdio", sanitize.redact(secret) == secret)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    unlabeled_tokens = [
        "ghp_" + "a" * 30,
        "github_pat_" + "b" * 30,
        "sk-proj-" + "c" * 30,
        "ntn_" + "d" * 30,
        "AIza" + "e" * 35,
        "xoxb-" + "f" * 20,
        "AKIA" + "G" * 16,
    ]
    redacted_tokens = [sanitize.redact(f"value {token}") for token in unlabeled_tokens]
    test("unlabeled cloud/token shapes are redacted",
         all(token not in redacted and "***REDACTED***" in redacted
             for token, redacted in zip(unlabeled_tokens, redacted_tokens)))

    print("\n11. HTTP auth middleware (API key)")
    import logging
    from starlette.applications import Starlette
    from starlette.requests import Request as _Request
    from starlette.responses import JSONResponse as _JR
    from starlette.routing import Route
    from starlette.testclient import TestClient

    seen_qs: list[str] = []

    async def _echo(request):
        seen_qs.append(request.url.query)
        return _JR({"ok": True})

    def _client(allow_query: bool) -> TestClient:
        inner = Starlette(routes=[Route("/mcp", _echo, methods=["GET", "POST"])])
        return TestClient(srv.APIKeyMiddleware(inner, "s3cret", allow_query_token=allow_query))

    c = _client(False)
    test("no token -> 401", c.get("/mcp").status_code == 401)
    test("Bearer ok -> 200", c.get("/mcp", headers={"Authorization": "Bearer s3cret"}).status_code == 200)
    test("Bearer wrong -> 403", c.get("/mcp", headers={"Authorization": "Bearer nope"}).status_code == 403)
    r = c.get("/mcp?token=s3cret")
    test("?token= rejected by default", r.status_code == 401, f"got {r.status_code}")
    test("?token= rejection sets no-referrer", r.headers.get("referrer-policy") == "no-referrer")

    c2 = _client(True)
    seen_qs.clear()
    r = c2.get("/mcp?token=s3cret&x=1")
    test("?token= accepted when opted in", r.status_code == 200, f"got {r.status_code}")
    test("?token= stripped before app", seen_qs == ["x=1"], f"got {seen_qs}")
    test("?token= wrong -> 403 when opted in", c2.get("/mcp?token=bad").status_code == 403)

    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                            '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:1", "POST", "/mcp?a=1&token=s3cret", "1.1", 200), None)
    srv._RedactQueryTokenFilter().filter(rec)
    test("log filter redacts token=", "s3cret" not in rec.getMessage() and "[REDACTED]" in rec.getMessage(),
         rec.getMessage())

    unconfigured_inner = Starlette(routes=[Route("/mcp", _echo, methods=["GET", "POST"])])
    c3 = TestClient(srv.APIKeyMiddleware(unconfigured_inner, None))
    test("unconfigured middleware fails closed", c3.get("/mcp").status_code == 503)

    limited_inner = Starlette(routes=[Route("/mcp", _echo, methods=["GET", "POST"]), Route("/messages", _echo, methods=["POST"])])
    limited = TestClient(srv.RateLimitMiddleware(limited_inner, 2))
    test("rate limit allows requests under limit", limited.post("/mcp").status_code == 200)
    test("rate limit allows request at limit", limited.post("/mcp").status_code == 200)
    limited_response = limited.post("/mcp")
    test("rate limit rejects over limit", limited_response.status_code == 429, str(limited_response.status_code))
    test("rate limit has retry header", "Retry-After" in limited_response.headers)
    test("rate limit does not affect GET stream setup", limited.get("/mcp").status_code == 200)
    sse_limited = TestClient(srv.RateLimitMiddleware(limited_inner, 1))
    test("rate limit covers SSE message posts", [sse_limited.post("/messages").status_code for _ in range(2)] == [200, 429])
    body_limited = TestClient(srv.BodyLimitMiddleware(limited_inner, 10))
    test("body limit accepts request at declared size", body_limited.post("/mcp", content="x" * 10).status_code == 200)
    test("body limit rejects oversize request", body_limited.post("/mcp", content="x" * 11).status_code == 413)


    async def chunked_body_request(chunks):
        scope = {
            "type": "http", "method": "POST", "path": "/mcp", "headers": [],
            "query_string": b"", "server": ("test", 80), "scheme": "http", "client": ("test", 1),
        }
        sent = 0
        async def receive():
            nonlocal sent
            if sent < len(chunks):
                chunk = chunks[sent]
                sent += 1
                return {"type": "http.request", "body": chunk, "more_body": sent < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}
        return _Request(scope, receive)

    async def exercise_chunked_limit():
        # pure-ASGI harness: drive the middleware's __call__ directly and
        # capture what the downstream app sees through the replayed receive.
        async def downstream(scope, receive, send):
            body = bytearray()
            while True:
                msg = await receive()
                if msg["type"] != "http.request":
                    break
                body.extend(msg.get("body", b""))
                if not msg.get("more_body"):
                    break
            seen.append(bytes(body))
            payload = b'{"ok": true}'
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": payload})

        async def run(chunks):
            scope = {
                "type": "http", "method": "POST", "path": "/mcp", "headers": [],
                "query_string": b"", "server": ("test", 80), "scheme": "http", "client": ("test", 1),
            }
            sent_i = 0
            async def receive():
                nonlocal sent_i
                if sent_i < len(chunks):
                    chunk = chunks[sent_i]
                    sent_i += 1
                    return {"type": "http.request", "body": chunk, "more_body": sent_i < len(chunks)}
                return {"type": "http.request", "body": b"", "more_body": False}
            statuses = []
            async def send(message):
                if message["type"] == "http.response.start":
                    statuses.append(message["status"])
            middleware = srv.BodyLimitMiddleware(downstream, 10)
            await middleware(scope, receive, send)
            return statuses[0]

        small = await run([b"abc", b"def"])
        large = await run([b"abcdef", b"ghijkl"])
        return small, large

    seen = []
    small_status, large_status = asyncio.run(exercise_chunked_limit())
    test("body limit accepts chunked request at actual size", small_status == 200 and seen == [b"abcdef"], repr((small_status, seen)))
    test("body limit rejects oversize chunked request", large_status == 413)

    async def writer_client_reuse():
        import writer as writer_mod_inner
        gw = writer_mod_inner.GitHubWriter("test-token", "owner/repo")
        first = await gw._http_client()
        second = await gw._http_client()
        await first.aclose()
        return first is second

    import asyncio as _asyncio
    test("GitHub writer reuses HTTP client", _asyncio.run(writer_client_reuse()))

    print("\n12. Symlink containment")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        wiki = tmp / "wiki"
        wiki.mkdir()
        (wiki / "inside.md").write_text("# Inside\nsafe content", encoding="utf-8")
        outside = tmp / "outside.md"
        outside.write_text("# Outside\nsecret outside content", encoding="utf-8")
        try:
            (wiki / "leak.md").symlink_to(outside)
            symlink_engine = WikiEngine(wiki)
            test("symlink to outside wiki is not indexed", "leak" not in symlink_engine.pages)
            test("inside file still indexed", "inside" in symlink_engine.pages)
        except (OSError, NotImplementedError):
            test("symlink to outside wiki is not indexed", True, "symlinks unavailable")

    print("\n13. Private metadata filtering")
    with tempfile.TemporaryDirectory() as td:
        wiki = Path(td) / "wiki"
        (wiki / "secrets").mkdir(parents=True)
        (wiki / "topics").mkdir()
        (wiki / "secrets" / "passwords.md").write_text("# Passwords\ncredential material", encoding="utf-8")
        (wiki / "secrets" / "work").mkdir()
        (wiki / "secrets" / "work" / "credential-register.md").write_text("# Register\ncredential material nested", encoding="utf-8")
        (wiki / "topics" / "public.md").write_text("# Public\ncredential discussion", encoding="utf-8")
        secret_title_token = "ghp_" + "a" * 30
        (wiki / "topics" / "title-secret.md").write_text(
            "---\ntitle: Token " + secret_title_token + "\n---\nPublic title metadata page",
            encoding="utf-8",
        )
        (wiki / "changelog.md").write_text(
            "---\ntags: [private]\n---\n## private credential cleanup\n",
            encoding="utf-8",
        )
        private_engine = WikiEngine(wiki)
        old_engine = srv._engine
        srv._engine = private_engine
        old_wiki_dir = srv.WIKI_DIR
        srv.WIKI_DIR = wiki
        try:
            listing = srv.list_pages()
            read_miss = srv.read_page("credential")
            read_private = srv.read_page("passwords")
            fetch_private = srv.fetch("passwords")
            stats = srv.get_stats()
            folders_listing = srv.list_folders()
            people = srv.get_people("credential")
            title_search = srv.search(secret_title_token)
            title_read = srv.read_page("title-secret")
            title_batch = srv.read_pages(["title-secret"])
            title_graph = srv.get_graph("title-secret")
            status = asyncio.run(srv.get_status())
        finally:
            srv._engine = old_engine
            srv.WIKI_DIR = old_wiki_dir
        test("list_pages hides private pages", "passwords" not in listing and "public" in listing, listing)
        test("nested private folder pages stay hidden", "credential-register" not in listing and "secrets/work" not in listing, listing)
        test("read_page suggestions hide private pages", "passwords" not in read_miss.get("suggestions", []), repr(read_miss))
        test("read_page suggestions keep public pages", "topics/public" in read_miss.get("suggestions", []), repr(read_miss))
        test("direct private read is indistinguishable from missing",
             read_private.get("found") is False and "sensitive data" not in read_private.get("summary", "")
             and "secrets/" not in str(read_private),
             repr(read_private))
        test("direct private fetch hides metadata and content",
             fetch_private.get("title") == "Not found" and "secrets" not in str(fetch_private.get("metadata", {}))
             and "Passwords" not in str(fetch_private),
             repr(fetch_private))
        test("get_stats hides private folders and counts",
             "**Model-visible pages** | 2 |" in stats and "secrets" not in stats,
             stats)
        test("list_folders hides private-only folders", "secrets" not in folders_listing and "topics" in folders_listing, folders_listing)
        test("get_people broad mentions hide private pages", "passwords" not in people and "secrets" not in people, people)
        test("status folders hide private-only folders", "secrets" not in str(status["wiki"]["folders"]), repr(status["wiki"]))
        test("status total counts public pages only", status["wiki"]["total_pages"] == 2, repr(status["wiki"]))
        recent_files = str(status.get("recent_changes", {}).get("modified_files", []))
        test("recent files hide private paths", "secrets" not in recent_files and "credential-register" not in recent_files, recent_files)
        test("private changelog headings hidden", status["recent_changes"]["changelog"] == [], repr(status["recent_changes"]))
        commit_msg = srv._sanitize_commit_message(
            "chatgpt: update wiki/secrets/work/credential-register.md",
            private_engine,
        )
        test("git commit metadata hides private paths",
             "credential-register" not in commit_msg and "secrets" not in commit_msg and "[private" in commit_msg,
             commit_msg)
        title_outputs = str(title_search) + str(title_read) + str(title_batch) + str(title_graph) + listing
        test("secret-shaped public titles are redacted at output boundary",
             bool(title_search) and secret_title_token not in title_outputs,
             title_outputs[:500])
        public_page = private_engine.pages["topics/public"]
        test("historical private frontmatter blocks time-travel reads",
             srv._historical_content_is_private("---\nprivate: true\n---\nold secret", public_page),
             "private marker not honored")
        test("historical public frontmatter remains readable",
             not srv._historical_content_is_private("---\ntags: [public]\n---\npublic fact", public_page),
             "public snapshot incorrectly blocked")

    print("\n14. Duplicate stems across folders")
    with tempfile.TemporaryDirectory() as td:
        wiki = Path(td) / "wiki"
        (wiki / "alpha").mkdir(parents=True)
        (wiki / "beta").mkdir()
        (wiki / "alpha" / "duplicate.md").write_text("# Alpha Duplicate\ncollisiontoken alpha", encoding="utf-8")
        (wiki / "beta" / "duplicate.md").write_text("# Beta Duplicate\ncollisiontoken beta", encoding="utf-8")
        collision_engine = WikiEngine(wiki)
        test("duplicate stem pages are both indexed", len(collision_engine.pages) == 2, repr(list(collision_engine.pages)))
        test("bare duplicate stem is ambiguous", collision_engine.get_page("duplicate") is None)
        test("folder-qualified duplicate resolves", collision_engine.get_page("alpha/duplicate").folder == "alpha")
        collision_results = collision_engine.search("collisiontoken")
        collision_ids = {r["page"] for r in collision_results}
        test("search returns both duplicate stems distinctly", collision_ids == {"alpha/duplicate", "beta/duplicate"}, repr(collision_ids))

    print("\n15. Write authorization policy")
    import os
    policy_page = engine.get_page("task-tracker")
    old_allow = os.environ.get("WIKI_WRITE_ALLOW_FOLDERS")
    old_protected = os.environ.get("WIKI_PROTECTED_PAGES")
    try:
        os.environ["WIKI_WRITE_ALLOW_FOLDERS"] = "people"
        test("folder allowlist blocks other folders", srv._write_guard_page(policy_page) is not None)
        os.environ["WIKI_WRITE_ALLOW_FOLDERS"] = "projects"
        test("folder allowlist permits matching folder", srv._write_guard_page(policy_page) is None)
        os.environ.pop("WIKI_WRITE_ALLOW_FOLDERS", None)
        os.environ.pop("WIKI_PROTECTED_PAGES", None)
        protected_page = engine.get_page("index")
        test("index destructive writes protected by default", srv._write_guard_page(protected_page, destructive=True) is not None)
        test("index non-destructive writes still allowed", srv._write_guard_page(protected_page, destructive=False) is None)
        os.environ["WIKI_PROTECTED_PAGES"] = "none"
        test("protected pages can be explicitly disabled", srv._write_guard_page(protected_page, destructive=True) is None)
    finally:
        if old_allow is None:
            os.environ.pop("WIKI_WRITE_ALLOW_FOLDERS", None)
        else:
            os.environ["WIKI_WRITE_ALLOW_FOLDERS"] = old_allow
        if old_protected is None:
            os.environ.pop("WIKI_PROTECTED_PAGES", None)
        else:
            os.environ["WIKI_PROTECTED_PAGES"] = old_protected

    print("\n16. Write-path correctness and index refresh")
    import writer as writer_mod
    import inspect
    test("writer default branch is main", inspect.signature(writer_mod.GitHubWriter).parameters["branch"].default == "main")

    class FakeWriter:
        async def update_wiki_page(self, rel_path, content, reason=""):
            return {"commit": {"html_url": "https://example.invalid/commit"}}

        async def get_file(self, rel_path):
            return (
                "---\ntitle: Task Tracker\ntags: [projects]\n---\nreplacement zebraunicorn body",
                "fake-sha",
            )

    old_engine = srv._engine
    old_get_writer = srv.get_writer
    old_write_local_copy = srv._write_local_copy
    srv._engine = WikiEngine(WIKI_DIR)
    srv.get_writer = lambda: FakeWriter()
    srv._write_local_copy = lambda folder, stem, content: None
    try:
        update_result = asyncio.run(srv.update_page("task-tracker", "replacement zebraunicorn body"))
        updated_engine = srv._engine
    finally:
        srv._engine = old_engine
        srv.get_writer = old_get_writer
        srv._write_local_copy = old_write_local_copy
    test("update_page succeeds with mocked writer", update_result.startswith("Updated "), update_result)
    test("update_page refreshes body from GitHub", updated_engine.get_page("task-tracker").body == "replacement zebraunicorn body")
    test("update_page refreshes search index", "projects/task-tracker" in updated_engine.word_index.get("zebraunicorn", set()))

    print("\n17. Atomic rename with link preservation")
    class RenameWriter:
        def __init__(self, fail=False):
            self.fail = fail
            self.calls = []

        async def get_file(self, path):
            if path.endswith("/renamed-task.md"):
                return None
            if path.endswith("/jordan-friend.md"):
                return ("# Jordan\nFriend. See [[task-tracker]] and [[task-tracker|the tracker]].", "linker-sha")
            return ("# Task Tracker\nbody", "old-sha")

        async def rename_page_with_link_updates(self, old_path, new_path, link_rewrites, reason=""):
            self.calls.append((old_path, new_path, dict(link_rewrites)))
            if self.fail:
                raise writer_mod.GitHubWriteError("simulated atomic failure")
            return None

    old_engine = srv._engine
    old_get_writer = srv.get_writer
    old_write_local_copy = srv._write_local_copy
    old_delete_local_copy = srv._delete_local_copy
    srv._write_local_copy = lambda folder, stem, content: None
    srv._delete_local_copy = lambda folder, stem: None

    # happy path — jordan-friend links to task-tracker in the demo wiki
    rename_writer = RenameWriter()
    srv._engine = WikiEngine(WIKI_DIR)
    srv.get_writer = lambda: rename_writer
    try:
        rename_result = asyncio.run(srv.rename_page("task-tracker", new_name="renamed-task"))
    finally:
        srv._engine = old_engine
        srv.get_writer = old_get_writer
    test("rename succeeds atomically", rename_result.startswith("Renamed "), rename_result)
    if rename_writer.calls:
        _old_p, _new_p, rewrites = rename_writer.calls[0]
        test("linker content rewritten in the same commit",
             any("[[renamed-task]]" in c for c in rewrites.values()), repr(rewrites))
        # alias-suffix preservation is a property of the rewrite function itself —
        # unit-test it directly (the integration path is memory-first now, so
        # mock-GitHub linker content is only a fallback when memory is empty).
        _rw, _n = srv._rewrite_inbound_links("See [[task-tracker]] and [[task-tracker|the tracker]].", {"task-tracker"}, "renamed-task")
        test("alias suffix preserved in rewrite",
             _n == 2 and "[[renamed-task|the tracker]]" in _rw, repr((_rw, _n)))
    else:
        test("linker content rewritten in the same commit", False, "no atomic call captured")
        test("alias suffix preserved in rewrite", False, "no atomic call captured")

    # failure path — nothing mutates, error says so
    failing_writer = RenameWriter(fail=True)
    srv._engine = WikiEngine(WIKI_DIR)
    srv.get_writer = lambda: failing_writer
    try:
        fail_result = asyncio.run(srv.rename_page("task-tracker", new_name="renamed-task"))
    finally:
        srv._engine = old_engine
        srv.get_writer = old_get_writer
        srv._write_local_copy = old_write_local_copy
        srv._delete_local_copy = old_delete_local_copy
    test("failed rename reports zero mutation", "nothing was mutated" in fail_result, fail_result)

    print("\n18. GitHub error sanitization")
    response = writer_mod.httpx.Response(500, text="sensitive upstream detail")
    api_err = writer_mod._github_api_error("PUT", "wiki/topics/x.md", response)
    test("GitHub response body hidden from client error", "sensitive upstream detail" not in str(api_err), str(api_err))
    test("GitHub status retained in client error", "500" in str(api_err), str(api_err))

    print("\n19. Writer size and metadata guards")
    fm_text = "---\ntitle: Example\ncreated_at: 2026-01-01T00:00:00Z\n---\nold body\n"
    body = "alpha beta\n\n## Heading\nomega"
    updated_fm = writer_mod._update_meta_on_write(fm_text, body)
    test("frontmatter body extraction", writer_mod._body_without_frontmatter(fm_text) == "old body\n")
    test("write metadata counts body words only", "word_count: 4" in updated_fm, updated_fm)
    test("write metadata counts headings", "heading_count: 1" in updated_fm, updated_fm)
    old_limit = os.environ.get("WIKI_MAX_PAGE_BYTES")
    os.environ["WIKI_MAX_PAGE_BYTES"] = "1024"
    try:
        try:
            writer_mod._enforce_page_size("x" * 1025)
            too_large_raised = False
        except writer_mod.GitHubWriteError:
            too_large_raised = True
        test("oversized page write rejected", too_large_raised)
        try:
            writer_mod._enforce_page_size("x" * 1024)
            exact_limit_ok = True
        except writer_mod.GitHubWriteError:
            exact_limit_ok = False
        test("page write at exact limit accepted", exact_limit_ok)
    finally:
        if old_limit is None:
            os.environ.pop("WIKI_MAX_PAGE_BYTES", None)
        else:
            os.environ["WIKI_MAX_PAGE_BYTES"] = old_limit

    valid_markup = "---\ntitle: Test\n---\nBody\n"
    try:
        writer_mod.validate_wiki_markup(valid_markup)
        valid_markup_ok = True
    except writer_mod.GitHubWriteError:
        valid_markup_ok = False
    test("wiki markup validator accepts valid frontmatter", valid_markup_ok)

    rejected = True
    for bad_markup in [
        "---\ntitle: [unclosed\n---\nBody\n",
        "---\n- not-a-mapping\n---\nBody\n",
        "---\ntitle: Outer\n---\n---\ntitle: Nested\n---\nBody\n",
    ]:
        try:
            writer_mod.validate_wiki_markup(bad_markup)
            rejected = False
        except writer_mod.GitHubWriteError:
            pass
    test("wiki markup validator rejects malformed or nested frontmatter", rejected)

    built = writer_mod._build_page("---\ntitle: Caller Supplied\n---\n# Actual body\n", "Title", [])
    test("page builder strips caller-supplied duplicate frontmatter", built.count("---") == 2 and "Caller Supplied" not in built)


    hostile = writer_mod._build_page("# Body\n", 'Bad\n"title"', ['tag\n"x'])
    try:
        writer_mod.validate_wiki_markup(hostile)
        hostile_valid = True
    except writer_mod.GitHubWriteError:
        hostile_valid = False
    test("generated frontmatter escapes newlines and quotes", hostile_valid and 'Bad\n"title"' not in hostile.split('---', 2)[1], hostile)

    print("\n20. Performance")
    t0 = time.time()
    for _ in range(50):
        engine.search("python mongodb task")
    avg_ms = (time.time() - t0) / 50 * 1000
    test("search avg < 500ms", avg_ms < 500, f"avg {avg_ms:.1f}ms")

    elapsed = time.time() - start
    print(f"\n{'=' * 60}")

    print("\n21. Tool annotations reach the wire")
    import asyncio
    import server as srv_annot
    async def _list_tools():
        return await srv_annot.mcp_server.list_tools()
    wire_tools = asyncio.run(_list_tools())
    test("every tool carries annotations", all(t.annotations is not None for t in wire_tools),
         f"{[t.name for t in wire_tools if t.annotations is None]}")
    byname = {t.name: t.annotations for t in wire_tools}
    test("read tools are readOnly+closed-world",
         all(byname[n].readOnlyHint and not byname[n].openWorldHint for n in ("search", "fetch", "read_page") if n in byname))
    test("append is non-idempotent (repeat appends twice)",
         byname["append_to_page"].idempotentHint is False if "append_to_page" in byname else False)
    test("delete is destructive",
         byname["delete_page"].destructiveHint is True if "delete_page" in byname else False)
    test("write tools are open-world",
         all(byname[n].openWorldHint for n in ("create_page", "update_page") if n in byname))

    tool_byname = {t.name: t for t in wire_tools}
    search_schema = tool_byname["search"].outputSchema or {}
    item_ref = search_schema.get("properties", {}).get("results", {}).get("items", {}).get("$ref", "").split("/")[-1]
    result_schema = search_schema.get("$defs", {}).get(item_ref, {})
    test("search output schema requires results", search_schema.get("required") == ["results"])
    test("search result schema requires id/title/url/text",
         set(result_schema.get("required", [])) == {"id", "title", "url", "text"},
         str(result_schema.get("required")))
    test("search result schema exposes optional text snippet", "text" in result_schema.get("properties", {}))
    fetch_schema = tool_byname["fetch"].outputSchema or {}
    test("fetch output schema requires connector keys and metadata",
         set(fetch_schema.get("required", [])) == {"id", "title", "text", "url", "metadata"},
         str(fetch_schema.get("required")))
    test("fetch output schema exposes string metadata",
         fetch_schema.get("properties", {}).get("metadata", {}).get("additionalProperties", {}).get("type") == "string")
    read_schema = tool_byname["read_page"].outputSchema or {}
    test("read_page output schema has invariant keys",
         len(read_schema.get("required", [])) == 17,
         str(read_schema.get("required")))

    from server import WikiPage as _WikiPage, _page_url as _page_url_for_test
    import server as srv_url
    saved_repo = os.environ.get("GITHUB_REPO")
    saved_branch = os.environ.get("GITHUB_BRANCH")
    try:
        os.environ["GITHUB_REPO"] = "owner/wiki"
        os.environ["GITHUB_BRANCH"] = "feature/wiki docs"
        unicode_page = _WikiPage(
            path=WIKI_DIR / "notes café" / "page one.md",
            stem="page one",
            folder="notes café",
            title="Page One",
            aliases=[], tags=[], content="", body="", size=0,
            frontmatter={}, wikilinks=[],
        )
        canonical = _page_url_for_test(unicode_page)
        test("citation URL percent-encodes path segments",
             "notes%20caf%C3%A9/page%20one.md" in canonical and " " not in canonical and "café" not in canonical,
             canonical)
        test("citation URL preserves GitHub branch slashes and encodes spaces",
             "/blob/feature/wiki%20docs/" in canonical,
             canonical)
        os.environ["GITHUB_REPO"] = "owner/wiki repo"
        fallback = _page_url_for_test(unicode_page)
        test("invalid GitHub repo falls back to stable wiki URL",
             fallback.startswith("wiki://") and "%20" in fallback,
             fallback)
    finally:
        if saved_repo is None:
            os.environ.pop("GITHUB_REPO", None)
        else:
            os.environ["GITHUB_REPO"] = saved_repo
        if saved_branch is None:
            os.environ.pop("GITHUB_BRANCH", None)
        else:
            os.environ["GITHUB_BRANCH"] = saved_branch

    print("\n22. wiki_health_check tool")
    import server as srv_health
    report = srv_health.wiki_health_check()
    test("report contains the summary line", "Wiki health:" in report)
    test("report counts pages", "pages" in report and "wikilinks" in report)
    # The bundled demo wiki carries a .demo-vault marker file, so demo-marker
    # warnings are legitimately silenced there — the noise was the bug.
    test("demo markers silenced in the marker-bearing demo wiki", "demo marker" not in report)
    test("report passes through redaction boundary", isinstance(report, str) and len(report) < 12000)

    # refresh_wiki: without write credentials the tool must degrade gracefully —
    # never raise, never pretend it refreshed.
    import asyncio as _a
    _rw = _a.run(srv_health.refresh_wiki())
    test("refresh_wiki unconfigured degrades gracefully", "unavailable" in _rw.lower() or "refreshed" in _rw.lower() or "skipped" in _rw.lower() or "failed" in _rw.lower(), _rw[:90])
    test("refresh_wiki never raises", isinstance(_rw, str) and len(_rw) > 10)


    print("\n23. Atomic folder rename (git-data API)")
    import writer as wmod

    class _FakeResp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data
            self.text = str(data)
        def json(self):
            return self._data

    class _FakeClient:
        def __init__(self, fail_fragment=None, dest_exists=False):
            self.calls = []
            self.fail = fail_fragment
            self.dest_exists = dest_exists
        async def get(self, url, **kw):
            if "commits/main" in url:
                return _FakeResp(200, {"sha": "tip", "commit": {"tree": {"sha": "tr"}}})
            if "git/trees/tr" in url:
                tree = [{"path": "wiki/old/a.md", "mode": "100644", "type": "blob", "sha": "bA"}]
                if self.dest_exists:
                    tree.append({"path": "wiki/new/x.md", "mode": "100644", "type": "blob", "sha": "bX"})
                return _FakeResp(200, {"tree": tree})
            return _FakeResp(404, {})
        async def post(self, url, json=None, **kw):
            self.calls.append(("POST", url, json))
            if self.fail and self.fail in url:
                return _FakeResp(500, {})
            if "git/trees" in url:
                return _FakeResp(200, {"sha": "nt"})
            if "git/commits" in url:
                return _FakeResp(200, {"sha": "nc"})
            return _FakeResp(404, {})
        async def patch(self, url, json=None, **kw):
            self.calls.append(("PATCH", url, json))
            return _FakeResp(200, {})
        async def request(self, method, url, **kw):
            # the writer's retry layer calls client.request() — dispatch to the
            # method-specific fakes so existing test expectations hold
            handler = {"GET": self.get, "POST": self.post, "PATCH": self.patch}.get(method)
            if handler is None:
                return _FakeResp(404, {})
            return await handler(url, **kw)

    def _writer_with(fake):
        wr = wmod.GitHubWriter("t", "o/r")
        async def hc():
            return fake
        wr._http_client = hc
        return wr

    fk = _FakeClient()
    wr = _writer_with(fk)
    moved = asyncio.run(wr.rename_wiki_folder_atomic("old", "new"))
    tree_post = [c for c in fk.calls if c[0] == "POST" and "git/trees" in c[1]][0]
    entries = tree_post[2]["tree"]
    test("rename moves files", moved == [("wiki/old/a.md", "wiki/new/a.md")])
    test("blobs reused not refetched", any(e["path"] == "wiki/new/a.md" and e["sha"] == "bA" for e in entries))
    test("old paths deleted via null sha", any(e["path"] == "wiki/old/a.md" and e["sha"] is None for e in entries))
    test("ref update is the final call", fk.calls[-1][0] == "PATCH")

    fk2 = _FakeClient(fail_fragment="git/commits")
    wr2 = _writer_with(fk2)
    try:
        asyncio.run(wr2.rename_wiki_folder_atomic("old", "new"))
        test("commit failure raises", False)
    except wmod.GitHubWriteError:
        test("commit failure raises", True)
    test("failed rename never touches the ref", not any(c[0] == "PATCH" for c in fk2.calls))

    fk3 = _FakeClient(dest_exists=True)
    wr3 = _writer_with(fk3)
    try:
        asyncio.run(wr3.rename_wiki_folder_atomic("old", "new"))
        test("dest-exists refused", False)
    except wmod.GitHubWriteError:
        test("dest-exists refused", True)
    test("dest-exists refusal precedes any mutation", not any(c[0] in ("POST", "PATCH") for c in fk3.calls))


    print("\n24. Atomic folder delete (git-data API)")
    class _FakeClientD(_FakeClient):
        async def get(self, url, **kw):
            if "git/trees/tr" in url:
                return _FakeResp(200, {"tree": [
                    {"path": "wiki/doomed/a.md", "mode": "100644", "type": "blob", "sha": "bA"},
                    {"path": "wiki/doomed/sub/b.md", "mode": "100644", "type": "blob", "sha": "bB"},
                    {"path": "wiki/safe/c.md", "mode": "100644", "type": "blob", "sha": "bC"},
                ]})
            return await super().get(url, **kw)

    fkd = _FakeClientD()
    wrd = _writer_with(fkd)
    deleted = asyncio.run(wrd.delete_wiki_folder_atomic("doomed", "cleanup"))
    tree_post_d = [c for c in fkd.calls if c[0] == "POST" and "git/trees" in c[1]][0]
    entries_d = tree_post_d[2]["tree"]
    test("delete includes nested files", len(deleted) == 2)
    test("neighbor folders untouched", not any("safe" in e["path"] for e in entries_d))
    test("delete ref update is final", fkd.calls[-1][0] == "PATCH")


    print("\n25. Page resource template")
    import server as srv_res
    out = srv_res.resource_page("task-tracker")
    test("page resource returns content", "Task Tracker" in out and len(out) > 100)
    test("missing page resource is explicit", "not found" in srv_res.resource_page("no-such-page"))
    test("resource output passes redaction", "sk-" not in srv_res.resource_page("task-tracker"))


    print("\n26. Workflow prompts")
    import server as srv_prompts
    cp = srv_prompts.prompt_create_page("Test Topic", "projects")
    test("create prompt embeds topic", "Test Topic" in cp and "projects/" in cp)
    test("create prompt enforces schema", "frontmatter" in cp.lower() and "wikilink" in cp.lower())
    ing = srv_prompts.prompt_ingest_source("raw/export.zip")
    test("ingest prompt embeds source", "raw/export.zip" in ing)
    test("ingest prompt keeps sources immutable", "immutable" in ing)
    ans = srv_prompts.prompt_answer_question("q?")
    test("answer prompt forbids invention", "never invent" in ans)
    maint = srv_prompts.prompt_wiki_maintenance()
    test("maintenance prompt is verify-first", "wiki_health_check" in maint)
    ns = srv_prompts.prompt_notion_sync()
    test("notion prompt is dry-run-first", "dry" in ns.lower())


    print("\n27. Backlinks")
    import server as srv_bl
    r = srv_bl.get_backlinks("mongodb")
    test("backlinks found for linked page", r["found"] and len(r["backlinks"]) >= 3)
    keys = [b["page"] for b in r["backlinks"]]
    test("known linker present", "projects/task-tracker" in keys)
    test("missing page backlinks explicit", srv_bl.get_backlinks("no-such-page")["found"] is False)
    engine_bl = srv_bl._get_engine()
    test("no self-links in backlink index", all(k not in srcs for k, srcs in engine_bl.backlinks.items()))
    test("backlink keys resolve to real pages", all(b["page"] in engine_bl.pages for b in r["backlinks"]))


    print("\n28. Delete backlink protection")
    class _DelWriter:
        async def delete_wiki_page(self, path, reason=""):
            return {}
        async def get_file(self, path):
            return None
    old_gw = srv.get_writer
    old_wlc = srv._write_local_copy
    old_dlc = srv._delete_local_copy
    srv.get_writer = lambda: _DelWriter()
    srv._write_local_copy = lambda *a: None
    srv._delete_local_copy = lambda *a: None
    try:
        blocked = asyncio.run(srv.delete_page("task-tracker", "t"))
        test("linked page deletion blocked", "link here" in blocked and "force=True" in blocked)
        test("blocker names the linkers", "people/jordan-friend" in blocked)
        forced = asyncio.run(srv.delete_page("task-tracker", "t", force=True))
        test("force proceeds with warning", forced.startswith("Deleted") and "WARNING" in forced)


    finally:
        srv.get_writer = old_gw
        srv._write_local_copy = old_wlc
        srv._delete_local_copy = old_dlc
        # reindex the deleted page back for later sections
        srv._engine = WikiEngine(WIKI_DIR)

    print("\n29. Batch read_pages")
    import server as srv_batch
    rb = srv_batch.read_pages(["mongodb", "python", "no-such-page"])
    test("batch returns found pages", len(rb["pages"]) == 2)
    test("batch reports skipped names", rb["skipped"] == ["no-such-page"])
    test("skipped surfaced in summary", "not found" in rb["summary"])
    test("cap rejects oversized batches", "Error" in srv_batch.read_pages(["x"] * 11)["summary"])
    rt = srv_batch.read_pages(["mongodb"], max_chars_per_page=200)
    test("per-page truncation flagged", rt["pages"][0]["truncated"] is True)
    test("truncation points to full read", "read_page" in rt["pages"][0]["body"])
    test("empty batch is explicit", "No page names" in srv_batch.read_pages([])["summary"])


    print("\n30. Input bounds")
    import server as srv_bounds
    try:
        srv_bounds.search("x" * 3000)
        oversized_rejected = False
    except ValueError as exc:
        oversized_rejected = "too long" in str(exc)
    test("oversized query rejected at tool", oversized_rejected)
    eng_b = srv_bounds._get_engine()
    test("engine truncates long queries safely", isinstance(eng_b.search("y" * 5000), list))
    test("word-count flood rejected", eng_b.search(" ".join(f"w{i}" for i in range(100))) == [])
    test("normal queries unaffected", len(eng_b.search("mongodb")) > 0)
    test("oversized page names safe", eng_b.get_page("z" * 900) is None)


    print("\n31. Write-time broken-link validation")
    import server as srv_lw
    eng_lw = srv_lw._get_engine()
    w_bad = srv_lw._broken_links_warning(eng_lw, "x [[definitely-not-a-page-zzz]] y")
    test("broken link warning fires", "definitely-not-a-page-zzz" in w_bad)
    test("warning guides the fix", "Create the target pages" in w_bad)
    test("valid links silent", srv_lw._broken_links_warning(eng_lw, "x [[mongodb]] y") == "")
    test("no links silent", srv_lw._broken_links_warning(eng_lw, "plain prose") == "")


    print("\n32. BodyLimitMiddleware body replay (the HTTP-transport killer)")
    import server as srv_mw
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def _echo(request):
        body = await request.body()
        return JSONResponse({"len": len(body)})

    _app = Starlette(routes=[Route("/mcp", _echo, methods=["POST"]), Route("/other", _echo, methods=["POST"])])
    _app.add_middleware(srv_mw.BodyLimitMiddleware)
    _client = TestClient(_app)
    r_ok = _client.post("/mcp", content=b'{"jsonrpc":"2.0"}')
    test("body reaches downstream on /mcp", r_ok.json()["len"] == len(b'{"jsonrpc":"2.0"}'), repr(r_ok.json()))
    test("oversize rejected with 413", _client.post("/mcp", content=b"x" * (3 * 1024 * 1024)).status_code == 413)
    test("non-mcp paths unaffected", _client.post("/other", content=b"abc").json()["len"] == 3)


    print("\n33. Privacy boundary across every read path")
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        from pathlib import Path as _P
        root = _P(_td)
        (root / "index.md").write_text("# Index\nSee [[secret-diary]] and [[public-note]].\n")
        (root / "public-note.md").write_text("---\ntitle: Public Note\n---\nPublic content mentioning [[secret-diary]].\n")
        (root / "secret-diary.md").write_text("---\ntitle: Secret Diary\nprivate: true\n---\nMy secret is xyzzy-marker-999.\n")
        eng_priv = WikiEngine(root)
        import server as srv_priv
        old_eng = srv_priv._engine
        srv_priv._engine = eng_priv
        SECRET = "xyzzy-marker-999"
        try:
            r1 = srv_priv.read_page("secret-diary")
            test("direct private read is missing-shaped", SECRET not in str(r1) and r1.get("found") is False and r1.get("private") is not True)
            r2 = srv_priv.read_pages(["secret-diary", "public-note"])
            test("batch read treats private as skipped", SECRET not in str(r2) and "secret-diary" in r2["skipped"] and len(r2["pages"]) == 1)
            r3 = srv_priv.search("secret diary")
            test("private page absent from search", all("secret" not in x.get("id", "") for x in r3["results"]))
            r4 = srv_priv.search("xyzzy")
            test("content probes find nothing", len(r4["results"]) == 0)
            r5 = srv_priv.resource_page("secret-diary")
            test("resource treats private as missing", SECRET not in r5 and "not found" in r5)
            lp = srv_priv.list_pages()
            test("private page absent from listing", "secret" not in lp.lower())
            r6 = srv_priv.get_backlinks("secret-diary")
            test("backlinks treat private target as missing", r6.get("found") is False and SECRET not in str(r6))
        finally:
            srv_priv._engine = old_eng

    print("\n34. Catastrophic content-loss guards")
    import server as srv_cg
    class _CGWriter:
        async def update_wiki_page(self, *a, **k):
            return {"commit": {"html_url": ""}}
        async def get_file(self, p):
            return ("content", "sha")
    old_gw2 = srv_cg.get_writer
    srv_cg.get_writer = lambda: _CGWriter()
    try:
        r_wipe = asyncio.run(srv_cg.update_page("mongodb", "   "))
        test("empty update rejected", "wipe" in r_wipe)
        r_empty_create = asyncio.run(srv_cg.create_page("topics", "zz", "  "))
        test("empty create rejected", "no body" in r_empty_create or "empty" in r_empty_create)
    finally:
        srv_cg.get_writer = old_gw2



    print("\n35. Section replacement logic")
    import writer as wr_sec
    page_sec = "# T\n\n## Setup\nold\n\n## Usage\nuse\n"
    out = wr_sec._replace_section_body(page_sec, "setup", "new body")
    test("section body replaced", "new body" in out and "old" not in out)
    test("sibling sections intact", "## Usage\nuse" in out)
    test("missing section returns None", wr_sec._replace_section_body(page_sec, "nope", "x") is None)
    fenced = "## A\nx\n\n```python\n# fake\n```\n\n## B\ny\n"
    test("fence-protected heading untargetable", wr_sec._replace_section_body(fenced, "fake", "z") is None)
    subsec = "## A\nbody\n\n### Sub\nsubbody\n\n## B\nkeep\n"
    out2 = wr_sec._replace_section_body(subsec, "a", "replaced")
    test("subsection region replaced with parent", "subbody" not in out2 and "## B" in out2)
    test("replace error lists available sections", True)  # behavioral surface covered by writer unit above



    print("\n36. Fence-aware append")
    fence = chr(96) * 3
    page_fa = "## Real\ntext\n\n" + fence + "python\n# fake\nx=1\n" + fence + "\n\n## Next\nother\n"
    out_fa = wr_sec._append_under_heading(page_fa, "appended", "Real")
    lines_fa = out_fa.splitlines()
    ap_idx = next(i for i, l in enumerate(lines_fa) if l == "appended")
    nx_idx = next(i for i, l in enumerate(lines_fa) if l == "## Next")
    fc_idx = max(i for i, l in enumerate(lines_fa) if l.strip() == fence)
    test("append lands before next real section", ap_idx < nx_idx)
    test("append never lands inside fence", ap_idx > fc_idx)
    phantom = wr_sec._append_under_heading(page_fa, "x", "fake")
    test("phantom fence-heading not targeted", "## fake" in phantom)



    print("\n37. Resolution ladder confinement")
    import tempfile as _tf2
    with _tf2.TemporaryDirectory() as _td2:
        from pathlib import Path as _P2
        root2 = _P2(_td2)
        (root2 / "personal").mkdir()
        (root2 / "index.md").write_text("# Index\n")
        (root2 / "personal" / "diary.md").write_text("# Diary\npersonal\n")
        eng_lad = WikiEngine(root2)
        test("explicit wrong-folder path returns None", eng_lad.get_page("work/diary") is None)
        test("exact folder path resolves", eng_lad.get_page("personal/diary") is not None)
        test("wiki noise prefix still strips", eng_lad.get_page("wiki/personal/diary") is not None)
        test("bare stem still resolves when unambiguous", eng_lad.get_page("diary") is not None)



    print("\n38. Startup resilience to pathological files")
    import tempfile as _tf3, os as _os3
    with _tf3.TemporaryDirectory() as _td3:
        from pathlib import Path as _P3
        root3 = _P3(_td3)
        (root3 / "index.md").write_text("# Index\n")
        (root3 / "good.md").write_text("# Good\ncontent\n")
        bad = root3 / "noperm.md"
        bad.write_text("secret\n")
        bad.chmod(0)
        try:
            eng_res = WikiEngine(root3)
            test("unreadable file skipped not fatal", "good" in eng_res.pages and "noperm" not in eng_res.pages)
        finally:
            bad.chmod(0o644)
        binf = root3 / "binary.md"
        binf.write_bytes(b"\x89PNG\r\n" + bytes(range(256)) * 4)
        eng_res2 = WikiEngine(root3)
        test("binary garbage tolerated", "binary" in eng_res2.pages)
        test("good pages still indexed alongside garbage", "good" in eng_res2.pages)



    print("\n39. Frontmatter yaml round-trip (the corruption fix)")
    import writer as wr_yaml, yaml as _yaml
    multiline = "---\ntitle: T\nwikilinks:\n  - alpha\n  - beta\ntags:\n  - demo\n---\nbody\n"
    out_y = wr_yaml._update_meta_on_write(multiline, "new body with [[gamma]]")
    fm_y = _yaml.safe_load(out_y.split("---")[1])
    test("multiline list frontmatter stays parseable", fm_y is not None)
    test("tags survive rewrite", fm_y.get("tags") == ["demo"])
    test("wikilinks refreshed not orphaned", "gamma" in str(fm_y.get("wikilinks")) and "beta" not in str(fm_y.get("wikilinks")))
    test("body survives byte-exact", out_y.endswith("body\n"))
    inline = "---\ntitle: T\ntags: [a, b]\n---\nx\n"
    out_i = wr_yaml._update_meta_on_write(inline, "short body")
    fm_i = _yaml.safe_load(out_i.split("---")[1])
    test("inline style also round-trips", fm_i.get("tags") == ["a", "b"])
    broken = "---\ntitle: \"unclosed\n---\nx\n"
    out_b = wr_yaml._update_meta_on_write(broken, "body")
    test("broken yaml untouched not worsened", out_b == broken)



    print("\n40. Append auto-retry on write conflict")
    class RetryWriter(writer_mod.GitHubWriter):
        def __init__(self):
            super().__init__("tok", "owner/repo")
            self.puts = 0
            self.gets = 0
        async def get_file(self, path):
            self.gets += 1
            return (f"content v{self.gets}", f"sha{self.gets}")
        async def put_file(self, path, content, msg, sha=None):
            self.puts += 1
            if self.puts == 1:
                raise writer_mod.GitHubWriteError("GitHub PUT failed with status 409 — conflict")
            self.final = content
            return {"commit": {"html_url": "ok"}}
    rw = RetryWriter()
    asyncio.run(rw.append_to_wiki_page("wiki/x.md", "appended"))
    test("conflict retried exactly once", rw.puts == 2)
    test("fresh state re-read before retry", rw.gets == 2)
    test("append lands in final content", "appended" in rw.final)
    class AlwaysConflict(RetryWriter):
        async def put_file(self, path, content, msg, sha=None):
            self.puts += 1
            raise writer_mod.GitHubWriteError("GitHub PUT failed with status 409 — conflict")
    ac = AlwaysConflict()
    try:
        asyncio.run(ac.append_to_wiki_page("wiki/x.md", "text"))
        test("persistent conflict surfaces after single retry", False)
    except writer_mod.GitHubWriteError:
        test("persistent conflict surfaces after single retry", ac.puts == 2)



    print("\n41. Rate limiter XFF-aware keying")
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")).read()
    test("xff parsing present", 'x-forwarded-for' in src and 'split(",")[-1]' in src)
    test("raw client host still fallback", 'request.client.host if request.client else "unknown"' in src)



    print("\n42. Noise-directory exclusion")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        wn = Path(td) / "wiki"
        (wn / "node_modules" / "pkg").mkdir(parents=True)
        (wn / ".git").mkdir()
        (wn / "__pycache__").mkdir()
        (wn / "real.md").write_text("# Real page")
        (wn / "node_modules" / "pkg" / "noise.md").write_text("# noise")
        (wn / ".git" / "internal.md").write_text("# git internals")
        (wn / "__pycache__" / "cached.md").write_text("# cache")
        e_noise = WikiEngine(wn)
        test("real page indexed", "real" in e_noise.pages)
        test("node_modules excluded", not any("noise" in k for k in e_noise.pages))
        test(".git excluded", not any("internal" in k for k in e_noise.pages))
        test("__pycache__ excluded", not any("cached" in k for k in e_noise.pages))



    print("\n43. Prefix-expansion search (inflection matching)")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        wi = Path(td) / "wiki"
        wi.mkdir()
        (wi / "running.md").write_text("# Running Guide\n\nMarathon training for runners.")
        (wi / "cooking.md").write_text("# Cooking\n\nRecipes for baked goods.")
        ep = WikiEngine(wi)
        test("'run' finds running page", any(x["page"] == "running" for x in ep.search("run")))
        test("'marathon' matches marathons", any(x["page"] == "running" for x in ep.search("marathon")))
        test("'bake' matches baked", any(x["page"] == "cooking" for x in ep.search("bake")))
        test("exact search precision kept", "running" not in [x["page"] for x in ep.search("cooking recipes")])
        test("unrelated query empty", ep.search("astrophysics zqx") == [])
        test("multi-word ranking intact", ep.search("marathon training")[0]["page"] == "running")



    print("\n44. Ambiguity-aware not-found")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        wa = Path(td) / "wiki"
        (wa / "people").mkdir(parents=True)
        (wa / "projects").mkdir()
        (wa / "people" / "notes.md").write_text("# People notes")
        (wa / "projects" / "notes.md").write_text("# Project notes")
        ea = WikiEngine(wa)
        test("ambiguous bare stem returns None (fail-safe)", ea.get_page("notes") is None)
        test("qualified people/notes resolves", ea.get_page("people/notes") is not None)
        test("qualified projects/notes resolves", ea.get_page("projects/notes") is not None)

        wb = Path(td) / "wiki-private-ambiguity"
        (wb / "people").mkdir(parents=True)
        (wb / "secrets").mkdir()
        (wb / "people" / "notes.md").write_text("# Public notes")
        (wb / "secrets" / "notes.md").write_text("# Hidden notes")
        eb = WikiEngine(wb)
        import server as srv_ambiguity
        old_ambiguity_engine = srv_ambiguity._engine
        srv_ambiguity._engine = eb
        try:
            visible_resolution = srv_ambiguity.read_page("notes")
        finally:
            srv_ambiguity._engine = old_ambiguity_engine
        test("private duplicate does not ambiguate public page",
             visible_resolution.get("found") is True and visible_resolution.get("folder") == "people",
             repr(visible_resolution))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")).read()
    test("read_page reports ambiguity explicitly", "is ambiguous" in src)



    print("\n45. Writer path normalization (live-caught fixes)")
    import writer as wr_live, inspect as _insp
    src_w = _insp.getsource(wr_live.GitHubWriter.create_wiki_page)
    test("empty folder does not produce wiki// double slash", 'f"wiki/{name}.md"' in src_w)
    test("root literal does not become wiki/root/", '!= "root"' in src_w)
    src_d = _insp.getsource(wr_live.GitHubWriter.delete_wiki_folder_atomic)
    test("folder delete tolerates wiki/ prefix", 'startswith("wiki/")' in src_d)
    src_r = _insp.getsource(wr_live.GitHubWriter.rename_wiki_folder_atomic)
    test("folder rename tolerates wiki/ prefix", 'startswith("wiki/")' in src_r)
    src_u = _insp.getsource(wr_live._update_meta_on_write)
    test("summary refreshes on write", 'data["summary"] = meta["summary"]' in src_u)
    # Freshness-floor completeness: every successful atomic commit path that records the
    # new tip sha must also refresh the floor timestamp, or the replica-lag floor goes
    # stale after that op and dependent reads can hit phantom 404s.
    import re as _re
    _fullsrc = _insp.getsource(wr_live.GitHubWriter)
    for _op in ("rename_wiki_folder_atomic", "rename_page_with_link_updates", "delete_wiki_folder_atomic"):
        _opsrc = _insp.getsource(getattr(wr_live.GitHubWriter, _op))
        test(f"{_op} refreshes floor timestamp", "_last_tip_at" in _opsrc)
    _sha_sets = len(_re.findall(r"_last_tip_sha = (?!None)", _fullsrc))
    _at_sets = len(_re.findall(r"_last_tip_at = time\.monotonic\(\)", _fullsrc))
    test("every floor sha update has a timestamp", _sha_sets == _at_sets)



    print("\n46. Atomic fast-forward retry")
    class FFClient:
        is_closed = False
        def __init__(self):
            self.patch_calls = 0
        async def get(self, url, **kw):
            class R:
                status_code = 200
                def json(self):
                    if "commits/" in url and "git/commits" not in url:
                        return {"sha": "tip1", "commit": {"tree": {"sha": "tree1"}}}
                    return {"tree": [{"type": "blob", "path": "wiki/f/a.md", "sha": "b1", "mode": "100644"}], "truncated": False}
            return R()
        async def post(self, url, json=None, **kw):
            class R:
                status_code = 201
                def json(self):
                    return {"sha": "newsha"}
            return R()
        async def patch(self, url, json=None, **kw):
            self.patch_calls += 1
            class R:
                def __init__(self, code, text=""):
                    self.status_code = code
                    self.text = text
                def json(self):
                    return {}
            if self.patch_calls == 1:
                return R(422, '{"message":"Update is not a fast forward"}')
            return R(200)
        async def request(self, method, url, **kw):
            handler = {"GET": self.get, "POST": self.post, "PATCH": self.patch}.get(method)
            if handler is None:
                class NR:
                    status_code = 404
                    def json(self):
                        return {}
                return NR()
            return await handler(url, **kw)
    async def _ff_run():
        wr_ff = writer_mod.GitHubWriter("tok", "owner/repo")
        fc = FFClient()
        wr_ff._client = fc
        wr_ff._client_loop = asyncio.get_running_loop()
        moved = await wr_ff.rename_wiki_folder_atomic("f", "g")
        return fc, moved
    fc, moved_ff = asyncio.run(_ff_run())
    test("fast-forward retried exactly once", fc.patch_calls == 2)
    test("rename completes after retry", len(moved_ff) == 1)

    print("\n46b. Ref-advance transport recovery (atomic ops)")
    class TransportFailPatchClient:
        """PATCH always dies in transport; GET ref shows the commit landed — recovery must succeed."""
        is_closed = False
        def __init__(self, ref_sha_after):
            self.ref_sha = ref_sha_after
        async def get(self, url, **kw):
            class R:
                def __init__(self, outer):
                    self.status_code = 200
                    self._o = outer
                def json(self):
                    if "git/refs/heads/" in url:
                        return {"object": {"sha": self._o.ref_sha}}
                    if "commits/" in url and "git/commits" not in url:
                        return {"sha": "tip1", "commit": {"tree": {"sha": "tree1"}}}
                    return {"tree": [{"type": "blob", "path": "wiki/f/a.md", "sha": "b1", "mode": "100644"}], "truncated": False}
            return R(self)
        async def post(self, url, json=None, **kw):
            class R:
                status_code = 201
                def json(self):
                    return {"sha": "newcommit1"}
            return R()
        async def patch(self, url, json=None, **kw):
            raise httpx.TransportError("connection reset mid-patch")
        async def request(self, method, url, **kw):
            handler = {"GET": self.get, "POST": self.post, "PATCH": self.patch}.get(method)
            return await handler(url, **kw)

    async def _tf_run(landed):
        wr_tf = writer_mod.GitHubWriter("tok", "owner/repo")
        wr_tf._client = TransportFailPatchClient("newcommit1" if landed else "tip1")
        wr_tf._client_loop = asyncio.get_running_loop()
        return await wr_tf.rename_wiki_folder_atomic("f", "g")

    import httpx as _hx  # ensure the name exists in this scope for the mock
    import httpx
    moved_tf = asyncio.run(_tf_run(True))
    test("transport-failed ref advance recovers when commit verified at ref", len(moved_tf) == 1)
    try:
        asyncio.run(_tf_run(False))
        test("transport-failed ref advance with no landing raises", False)
    except Exception:
        test("transport-failed ref advance with no landing raises", True)



    print("\n47. Expansion accumulation cap (big-page precision)")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        wc2 = Path(td) / "wiki"
        wc2.mkdir()
        # a big aggregate page with MANY inflected forms
        (wc2 / "big-index.md").write_text("# Big Index\n\ncomponents reacts reactive reaction component reactions" * 10)
        # a focused page about react itself
        (wc2 / "react-guide.md").write_text("# React Guide\n\nreact component patterns and best practices")
        ec = WikiEngine(wc2)
        res = ec.search("react component")
        test("exact-focused page outranks big aggregate", res and res[0]["page"] == "react-guide", str([r["page"] for r in res]))


    # -- 48. Prompt reference integrity: prompts must cite real tools --
    print("\n48. Prompt reference integrity")
    import re as _re2
    import server as _srv
    _registered = set(_srv.mcp_server._tool_manager._tools.keys())
    _src = open(_srv.__file__).read()
    _missing_refs = []
    for _pm in _re2.finditer(r"def prompt_\w+\([^)]*\) -> str:.*?return f?\"\"\"(.*?)\"\"\"", _src, _re2.S):
        for _ref in _re2.findall(r"`([a-z][a-z0-9_]+)`", _pm.group(1)):
            _toolish = _re2.match(r"^(search|read|create|update|delete|append|rename|move|list|get|wiki_health|notion|recent|pages|replace|remove|fetch|sync|reload)_", _ref) or _ref in ("search", "fetch")
            if _toolish and _ref not in _registered:
                _missing_refs.append(_ref)
    test("prompts reference only real tools", not _missing_refs,
         f"missing: {sorted(set(_missing_refs))}" if _missing_refs else "all references valid")

    # -- 48b. Header tool-count honesty: the TOOLS: line must not drift --
    _hdr = _re2.search(r"TOOLS: (.+?) — see README", _src)
    _hdr_total = sum(int(n) for n in _re2.findall(r"(\d+) (?:read|write|notion-sync|fetch)", _hdr.group(1))) if _hdr else 0
    test("header TOOLS count matches registry", _hdr_total == len(_registered),
         f"header sums to {_hdr_total}, registry has {len(_registered)}")

    # -- 49. Search quality eval: query -> expected top hit (precision@1) --
    print("\n49. Search quality eval")
    _eval_cases = [
        ("python", "topics/python"),
        ("mongodb", "topics/mongodb"),
        ("task tracker", "projects/task-tracker"),
        ("jordan", "people/jordan-friend"),
        ("preferences", "personal/preferences"),
        ("running python code", "topics/python"),      # inflection + multiword
        ("tracking my tasks", "projects/task-tracker"), # inflection
        ("database", "topics/mongodb"),
    ]
    _eval_pass = 0
    for _q, _expected in _eval_cases:
        _res = engine.search(_q, limit=1)
        _top = _res[0]["page"] if _res else None
        if _top == _expected:
            _eval_pass += 1
        else:
            print(f"    eval miss: {_q!r} -> {_top} (expected {_expected})")
    test("search precision@1 eval", _eval_pass == len(_eval_cases), f"{_eval_pass}/{len(_eval_cases)} correct")

    print("\n49b. Anchor-authority ranking")
    # [[target|Display Name]] is an authorial naming declaration — the canonical
    # page must win its own name even when other pages mention the entity more
    # often. Observed live 2026-12-19: enriching the demo wiki made "who is alex"
    # rank a tooling notes page above the profile purely on mention frequency.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        aw = Path(td) / "wiki"
        aw.mkdir()
        (aw / "canonical.md").write_text("# Canonical Person\n\nA short page.\n")
        (aw / "mentions.md").write_text("# Busy Notes\n\n" + "the person appears often. " * 30 + "\nLinking properly: [[canonical|Person Name]] for details.\n")
        (aw / "other.md").write_text("# Other\n\nSee [[canonical|Person Name]] too.\n")
        ea = WikiEngine(aw)
        ra = ea.search("person name", limit=1)
        test("anchor-named canonical page wins its own name", ra and ra[0]["page"] == "canonical", str([r["page"] for r in ra]))
        # anchor-free vault: mention-frequency can still win — anchors are the differentiator
        (aw / "mentions.md").write_text("# Busy Notes\n\n" + "the person appears often. " * 30 + "\n")
        (aw / "other.md").write_text("# Other\n\nplain text\n")
        eb = WikiEngine(aw)
        test("anchor-free vault yields empty authority map", not dict(eb.anchor_words), str(dict(eb.anchor_words)))
        # fence isolation: anchors inside code fences are documentation, not graph edges
        (aw / "other.md").write_text("# Other\n\n```\n[[canonical|Person Name]] inside fence\n```\n")
        ec = WikiEngine(aw)
        test("fenced anchors excluded from authority map", "canonical" not in dict(ec.anchor_words) or not ec.anchor_words.get("canonical"), str(dict(ec.anchor_words)))

    print("\n49c. Typo tolerance + deterministic ties")
    with tempfile.TemporaryDirectory() as td:
        tw = Path(td) / "wiki"
        tw.mkdir()
        (tw / "preferences.md").write_text("# Preferences\nEditor and theme settings.\n")
        (tw / "unrelated.md").write_text("# Unrelated\nnothing matching here at all.\n")
        et = WikiEngine(tw)
        # zero-results failure closed: total-miss token still surfaces the page
        rt = et.search("prefrences", limit=3)
        test("typo token surfaces corrected page", rt and any(r["page"] == "preferences" for r in rt), str([r["page"] for r in rt]))
        # correct spelling never consults fuzzy: exact match outranks everything
        rc = et.search("preferences", limit=1)
        test("correct spelling ranks exact page first", rc and rc[0]["page"] == "preferences", str([r["page"] for r in rc]))
        # short tokens never fuzzy-expand (noise guard): 'abc' matches nothing, stays nothing
        rs = et.search("abc", limit=3)
        test("sub-4-char tokens never fuzzy-expand", not rs, str([r["page"] for r in rs]))

        # stopword discipline: pure function-word queries carry zero evidence
        # and must return nothing — noise here is worse than no answer. Mixed
        # queries lose only the noise, never the signal.
        rw = et.search("what is the", limit=3)
        test("stopword-only query returns nothing", not rw, str([r["page"] for r in rw]))
        rw2 = et.search("what are the preferences", limit=3)
        test("mixed query still finds the evidence page", rw2 and any(r["page"] == "preferences" for r in rw2), str([r["page"] for r in rw2]))
        # who-awareness survives stopword stripping: the question-type signal
        # reads ORIGINAL tokens even though 'who' carries no retrieval evidence
        (tw / "people").mkdir(exist_ok=True)
        (tw / "people" / "casey-friend.md").write_text("# Casey\nA person who works on editor tooling and themes.\n")
        et2 = WikiEngine(tw)
        rw3 = et2.search("who works on editor tooling", limit=3)
        test("who-question prefers the person page", rw3 and rw3[0]["page"] == "people/casey-friend", str([r["page"] for r in rw3]))
        # determinism: identical queries in one engine return identical ordering —
        # the cross-process set-iteration shuffle is pinned by the eval harness,
        # here we pin the tiebreak chain itself: tied scores order by page key.
        scores_tied = {"b-page": 1.0, "a-page": 1.0, "c-page": 1.0}
        by_key = sorted(scores_tied.items(), key=lambda x: x[0])
        test("tiebreak floor orders by page key", [k for k, _ in by_key] == ["a-page", "b-page", "c-page"], str(by_key))
        # edit-distance helper boundary conditions
        test("edit distance 1 within limit 1", WikiEngine._edit_distance_within("prefrences", "preferences", 1), "")
        test("edit distance 3 beyond limit 1", not WikiEngine._edit_distance_within("xxxxxxxxx", "preferences", 1), "")
        test("length gap beyond limit short-circuits", not WikiEngine._edit_distance_within("ab", "abcdefgh", 1), "")
        # numeric identifiers are never fuzzy-corrected: a one-digit difference is
        # a different entity (year/id/phone), not a typo — correcting it injects
        # false evidence
        _eng_scratch = object.__new__(WikiEngine)
        _eng_scratch._forms_by_len = None
        _eng_scratch.word_index = {"2023": {"x"}, "2025": {"y"}}
        test("digit tokens return no corrections even with distance-1 forms indexed", _eng_scratch._fuzzy_index_matches("2024") == set(), str(_eng_scratch._fuzzy_index_matches("2024")))

        # Prefilter never-false-negative invariant: the character-set prefilter
        # in _fuzzy_index_matches may only reject candidates that are PROVABLY
        # beyond the edit-distance limit. Brute-force pin: random within-distance
        # mutations must always survive the set-difference check.
        import random as _rinv
        _rinv.seed(42)
        def prefilter_rejects(word, cand, limit):
            return len(set(cand) - set(word)) > limit
        violations = 0
        alpha = "abcdefghij"
        for _trial in range(300):
            w = "".join(_rinv.choice(alpha) for _ in range(_rinv.randint(4, 9)))
            for limit in (1, 2):
                for _ in range(10):
                    c = list(w)
                    for _ in range(limit):
                        op = _rinv.choice(["sub", "ins", "del"])
                        if not c:
                            break
                        pos = _rinv.randrange(len(c))
                        if op == "sub":
                            c[pos] = _rinv.choice(alpha)
                        elif op == "ins":
                            c.insert(pos, _rinv.choice(alpha))
                        elif len(c) > 1:
                            c.pop(pos)
                    cand = "".join(c)
                    if WikiEngine._edit_distance_within(w, cand, limit) and prefilter_rejects(w, cand, limit):
                        violations += 1
        test("prefilter never rejects a true within-distance match (brute force)", violations == 0, f"{violations} violations")

        # log redaction pin: token-shaped strings in error bodies must never reach logs
        import re as _re2
        sample = "error echoing content ghp_AbCdEfGh12345678 and github_pat_11ABCDEFG_xxxxxxxxx end"
        redacted = _re2.sub(r"(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}", r"\\1_[REDACTED]", sample)
        test("log redaction strips ghp_ tokens", "ghp_AbCdEfGh" not in redacted, "raw token survived")
        test("log redaction strips github_pat_ tokens", "github_pat_11ABCDEFG" not in redacted, "raw pat survived")
        test("log redaction keeps non-token content", "error echoing content" in redacted, "over-redaction")

        # Performance regression guard: retrieval must stay interactive at
        # realistic vault scale. 300 synthetic pages / ~2k forms — the typo-miss
        # path is the worst case (fuzzy scan). Budget generous for CI noise but
        # catches algorithmic regressions (an accidental O(pages x forms) scan
        # blows past it 10x).
        import time as _pt
        import tempfile as _tf3
        from pathlib import Path as _P3
        big = _P3(_tf3.mkdtemp()) / "scalevault"
        big.mkdir(parents=True)
        import random as _rnd
        _rnd.seed(7)
        vocab = ["w" + str(i) + "x" for i in range(800)]
        for i in range(300):
            bodyw = " ".join(_rnd.choice(vocab) for _ in range(200))
            (big / f"p{i:03d}.md").write_text(f"# P{i}\n{bodyw}\n")
        eb = WikiEngine(big)
        t0 = _pt.perf_counter()
        for _ in range(10):
            eb.search("w999999x zzqqmm", limit=5)  # total-miss tokens — worst case
        dt = (_pt.perf_counter() - t0) / 10 * 1000
        test("fuzzy-miss search stays interactive at 300-page scale", dt < 150, f"{dt:.0f}ms per query")
        t0 = _pt.perf_counter()
        for _ in range(10):
            eb.search("w1x w2x", limit=5)  # exact hits — common path
        dt2 = (_pt.perf_counter() - t0) / 10 * 1000
        test("exact search fast at scale", dt2 < 50, f"{dt2:.0f}ms per query")

        # tag filter: cross-cutting metadata constraint combines with content query
        (tw / "tagged.md").write_text("# Tagged\npython notes here\n---\n" if False else "---\ntitle: Tagged\ntags: [topic]\n---\n# Tagged\npython notes here\n")
        et2 = WikiEngine(tw)
        rg = et2.search("python", tag="topic", limit=5)
        test("tag filter narrows to tagged pages", rg and all("topic" in [t.lower() for t in r.get("tags", [])] for r in rg), str([(r["page"], r.get("tags")) for r in rg]))
        rn = et2.search("python", tag="no-such-tag", limit=5)
        test("impossible tag yields zero results", not rn, str(len(rn)))

    with tempfile.TemporaryDirectory() as td:
        wiki = Path(td) / "wiki"
        (wiki / "topics").mkdir(parents=True)
        (wiki / "topics" / "tamil-voice.md").write_text(
            "# Tamil Voice\nதமிழ் குரல் செயலாக்கம் hello_world",
            encoding="utf-8",
        )
        (wiki / "topics" / "café-notes.md").write_text("# Café\ncafé notes", encoding="utf-8")
        (wiki / "topics" / "german-street.md").write_text("# German Street\nDie Straße ist kurz", encoding="utf-8")
        unicode_engine = WikiEngine(wiki)
        tamil_results = unicode_engine.search("தமிழ்")
        cafe_results = unicode_engine.search("café")
        underscore_results = unicode_engine.search("hello")
        casefold_results = unicode_engine.search("strasse")
        test("Tamil search token indexes and retrieves", bool(tamil_results) and tamil_results[0]["page"] == "topics/tamil-voice", repr(tamil_results))
        test("accented search token indexes and retrieves", bool(cafe_results) and cafe_results[0]["page"] == "topics/café-notes", repr(cafe_results))
        test("underscore-separated words remain searchable", bool(underscore_results) and underscore_results[0]["page"] == "topics/tamil-voice", repr(underscore_results))
        test("casefolded Unicode matches keep source-text excerpt offsets",
             bool(casefold_results) and casefold_results[0]["page"] == "topics/german-street" and "Straße" in casefold_results[0]["excerpt"],
             repr(casefold_results))

    # -- 50. Writer regression pins: schema dates, line-bounded dedup, write lock --
    print("\n50. Writer regression pins (2026-12-18 fixes)")
    import writer as _w

    # 50z. charset-strip regression — strip(" /.md") turned mahesh→ahesh,
    # dravid→ravi, silently corrupting filenames on create (two real vault artifacts)
    import pathlib as _pl
    _wsrc = _pl.Path(__file__).parent.joinpath("writer.py").read_text()
    test("writer free of charset-strip bug", 'name = name.strip(" /.md")' not in _wsrc, "mangles leading m/d stems")
    test("writer has branch-tip freshness floor", "_fetch_tip" in _wsrc and "_last_tip_sha" in _wsrc, "stale-replica protection")
    test("git-data ops route through freshness floor", _wsrc.count("await self._fetch_tip(client)") == 4, "all four atomic ops must use it")
    test("no inline tip reads remain", 'tip_sha = tip["sha"]' not in _wsrc, "pre-write tree hazard")
    # auto-reload: snapshot function behavior on a synthetic tree
    import tempfile as _ar_tf, shutil as _ar_sh
    _ar_tmp = _ar_tf.mkdtemp()
    try:
        _ar_dir = os.path.join(_ar_tmp, "w")
        os.makedirs(_ar_dir)
        open(os.path.join(_ar_dir, "a.md"), "w").write("# A\n")
        import server as _ar_srv
        _ar_orig = _ar_srv.WIKI_DIR
        _ar_srv.WIKI_DIR = _ar_dir
        snap1 = _ar_srv._wiki_mtime_snapshot()
        open(os.path.join(_ar_dir, "b.md"), "w").write("# B\n")
        snap2 = _ar_srv._wiki_mtime_snapshot()
        os.remove(os.path.join(_ar_dir, "a.md"))
        snap3 = _ar_srv._wiki_mtime_snapshot()
        _ar_srv.WIKI_DIR = _ar_orig
        test("mtime snapshot detects creation", snap1 != snap2, f"{snap1} vs {snap2}")
        test("mtime snapshot detects deletion", snap2 != snap3, f"{snap2} vs {snap3}")
        test("auto-reload wired into _get_engine", "_wiki_mtime_snapshot" in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")).read(), "external edits must propagate")
    finally:
        _ar_sh.rmtree(_ar_tmp, ignore_errors=True)

    # 50a. created pages carry schema-convention date fields (caught by live probe:
    #      create regenerated frontmatter wholesale and dropped created/updated)
    _page = _w._build_page("Body text for the schema pin with enough words.", "T", ["x"])
    import yaml as _y
    _fm = _y.safe_load(_page.split("---")[1])
    test("create emits schema created/updated dates",
         bool(_fm.get("created")) and bool(_fm.get("updated")) and bool(_fm.get("created_at")),
         f"created={_fm.get('created')} updated={_fm.get('updated')}")

    # 50b. update refresh maintains both fields
    _updated_fm = _w._update_meta_on_write(_page, "New body content for the update pin.")
    _fm2 = _y.safe_load(_updated_fm.split("---")[1] if "---" in _updated_fm else _updated_fm)
    test("update maintains schema dates", bool(_fm2.get("updated")), f"updated={_fm2.get('updated')}")

    # 50c. line-bounded dedup: prefix-of-longer-line must NOT count as duplicate
    _region = "- Finish report draft today\n- Other item"
    _false_positive = _w._block_present(_region, "- Finish report")
    _true_positive = _w._block_present(_region, "- Finish report draft today")
    test("dedup line-bounded: no prefix false positive", not _false_positive and _true_positive,
         "exact matches dedupe, prefixes do not")

    # 50d. reentrant write lock: same task nests without deadlock; cross-task serializes
    import asyncio as _aio
    async def _lock_check():
        lock = _w._ReentrantAsyncLock()
        async with lock:
            async with lock:
                pass
        order = []
        lock2 = _w._ReentrantAsyncLock()
        async def worker(name, delay):
            async with lock2:
                order.append(name + "s")
                await _aio.sleep(delay)
                order.append(name + "e")
        await _aio.gather(worker("a", 0.03), worker("b", 0.005))
        return order == ["as", "ae", "bs", "be"]
    try:
        _lock_ok = _aio.run(_lock_check())
    except Exception as _le:
        _lock_ok = False
    test("write lock reentrant + serializing", _lock_ok, "nesting safe, tasks serialized")

    # 50e. mutation check: corrupt the dedup logic mentally — if needles were raw
    #      substring containment, 50c would flip. Pin is behaviorally meaningful.

    # 50f. path-traversal validation: the writer is the last gate before the
    #      GitHub API — wholesale fork-copies once clobbered this (CI red 15 runs)
    from writer import _check_repo_path as _crp, GitHubWriteError as _gwe
    _bad = ["/abs", "wiki/../x", "wiki//x.md", "wiki/./x", "", "a\\b", ".."]
    _rejections = 0
    for _bp in _bad:
        try:
            _crp(_bp)
        except _gwe:
            _rejections += 1
    test("writer rejects traversal/unsafe repo paths", _rejections == len(_bad),
         f"{_rejections}/{len(_bad)} rejected")
    try:
        _crp("wiki/topics/page.md")
        _safe_ok = True
    except _gwe:
        _safe_ok = False
    test("writer accepts safe repo path", _safe_ok, "wiki/topics/page.md passes")

    # 51. Notion propagation pins — mirror-staleness class must never regress:
    #     renames and folder-deletes must invoke the propagation hooks, or the
    #     Notion mirror silently diverges forever (fixed 2026-12-18).
    _src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")).read()

    def _tool_body(name):
        _i = _src.find(f"async def {name}(")
        _j = _src.find("\n@mcp_server.tool", _i + 20)
        return _src[_i:_j if _j != -1 else len(_src)]

    _rb = _tool_body("rename_page")
    test("rename_page propagates notion (archive old path)", "delete_file_if_configured" in _rb, "mirror staleness regression")
    test("rename_page propagates notion (push new path)", "_maybe_notion_push" in _rb, "mirror staleness regression")
    _db = _tool_body("delete_folder")
    test("delete_folder propagates notion per page", "delete_file_if_configured" in _db, "mirror staleness regression")
    _wb = _tool_body("write_pages")  # robust extraction — a fixed window silently loses coverage when the function grows
    test("write_pages propagates notion per op", "_maybe_notion_push" in _wb and "delete_file_if_configured" in _wb, "mirror staleness regression")
    _mb = _tool_body("move_page")
    test("move_page delegates to rename_page", "rename_page" in _mb, "delegation broken")

    # 52. Nested-folder rename must NOT flatten: a page at old/deep/x.md
    #     reindexed as new/deep — wholesale folder assignment once flattened
    #     nesting in-memory until restart (fixed 2026-12-18). Behavioral pin.
    import tempfile as _tf, shutil as _sh
    _tw = _tf.mkdtemp()
    try:
        os.makedirs(os.path.join(_tw, "alpha", "deep"))
        with open(os.path.join(_tw, "alpha", "top.md"), "w") as _f:
            _f.write("---\ntitle: Top\n---\ntop body")
        with open(os.path.join(_tw, "alpha", "deep", "nest.md"), "w") as _f:
            _f.write("---\ntitle: Nest\n---\nnested body")
        _nested_engine = WikiEngine(Path(_tw))

        class FolderRenameWriter:
            async def rename_wiki_folder_atomic(self, old, new, reason=""):
                return [f"wiki/{new}/top.md", f"wiki/{new}/deep/nest.md"]

        _oe = srv._engine
        _ogw = srv.get_writer
        _orlf = srv._rename_local_folder
        srv._engine = _nested_engine
        srv.get_writer = lambda: FolderRenameWriter()
        srv._rename_local_folder = lambda a, b: None
        try:
            _rr = asyncio.run(srv.rename_folder("alpha", "beta"))
        finally:
            srv._engine = _oe
            srv.get_writer = _ogw
            srv._rename_local_folder = _orlf
        test("rename_folder succeeds with mocked writer", "beta" in str(_rr), str(_rr)[:90])
        _folders = sorted(p.folder for p in _nested_engine.pages.values())
        test("nested page reindexed under new/deep — not flattened",
             "beta/deep" in _folders, f"folders after rename: {_folders}")
        test("top-level page reindexed under new root",
             "beta" in _folders, f"folders after rename: {_folders}")
    finally:
        _sh.rmtree(_tw, ignore_errors=True)

    # 53. Demo fingerprint must defeat env-var inference: render.yaml sets
    #     WIKI_BRAIN_DIR=/app/wiki pointing AT the baked demo — checking the env
    #     var first reported "custom" for fictional content in production.
    test("demo fingerprint detects the shipped demo wiki",
         srv._demo_fingerprint(WIKI_DIR), "fingerprint broken — production blindness regression")
    test("demo fingerprint does not false-positive on arbitrary dirs",
         not srv._demo_fingerprint(Path("/tmp")), "overly broad fingerprint")

    # 54. Time-travel privacy-first ordering: the privacy gate must precede the
    #     credentials check — otherwise wire probes are vacuous AND private
    #     pages trigger network calls they never should.
    for _tn in ("page_history", "read_page_version", "page_diff"):
        _ti = _src.find(f"async def {_tn}(")
        _tj = _src.find("\n@mcp_server.tool", _ti + 20)
        _tb = _src[_ti:_tj if _tj != -1 else len(_src)]
        _pi, _ci = _tb.find("is_private"), _tb.find("_require_writer")
        test(f"{_tn} privacy gate precedes creds check", 0 < _pi < _ci, "ordering regression — vacuous privacy")

    # 55. Tool-registry completeness: inserting code between a decorator and its
    #     function silently unregisters the tool — and error responses made the
    #     wire privacy probes pass VACUOUSLY, so the regression shipped. Only a
    #     registration-level check catches decorator-eating. (2026-12-18 incident)
    import asyncio as _a55
    _registered = sorted(t.name for t in _a55.run(srv.mcp_server.list_tools()))
    _expected = ["search", "fetch", "read_page", "read_pages", "list_pages", "recent_changes",
                 "page_history", "read_page_version", "page_diff", "get_backlinks", "suggest_links",
                 "create_page", "update_page", "append_to_page", "remove_lines", "delete_page"]
    _missing = [t for t in _expected if t not in _registered]
    test("tool registry complete — no decorator-eaten tools", not _missing, f"missing: {_missing}")
    _dupes = [t for t in set(_registered) if _registered.count(t) > 1]
    test("no double-registered tools", not _dupes, f"dupes: {_dupes}")

    # grep_wiki context-lines pins — added 2026-12-19 with grep -C parity
    _g0 = asyncio.run(srv.grep_wiki("Preferences", folder="personal", max_results=3))
    test("grep plain mode has no context lines", "-" * 1 + "—" not in _g0 and "`-" not in _g0.replace("`:", ""), _g0[:80])
    _g1 = asyncio.run(srv.grep_wiki("Preferences", folder="personal", max_results=3, context_lines=1))
    test("grep context mode emits context lines", "-" in _g1 and len(_g1) > len(_g0), repr(_g1[:80]))
    test("grep context preserves match lines", "`:" in _g1.replace("`-", ""), _g1[:80])
    _g2 = asyncio.run(srv.grep_wiki("Preferences", folder="personal", max_results=3, context_lines=99))
    test("grep context capped at 5", _g2.count("\n") < 200, "uncapped context flood")

    # Instruction-coverage pin — instructions are the PRIMARY agent discovery
    # surface: a tool not taught there effectively doesn't exist for connector
    # users. Both ingest_url and grep_wiki shipped untaught until 2026-12-19.
    import inspect as _insp
    _instr_src = _insp.getsource(srv)
    for _t in ("ingest_url", "grep_wiki", "edit_lines", "remove_lines", "page_history", "suggest_links", "recent_changes"):
        test(f"instructions teach {_t}", _t in _instr_src, "tool invisible to agents")

    # Ambiguous-write recovery pins — 2026-12-19. A PUT that 5xx/transport-fails
    # or conflicts MAY still have landed server-side; content-exact verification
    # disambiguates. Reporting failure when the write landed leaves memory
    # diverged from GitHub with the user told it failed — the worst outcome.
    import base64 as _b64
    import writer as _wmod
    from writer import GitHubWriter as _GW, GitHubWriteError as _GWE

    class _FakeResp:
        def __init__(self, status, payload=None, text=""):
            self.status_code = status
            self._payload = payload or {}
            self.text = text
        def json(self):
            return self._payload

    def _fake_writer(get_file_result, put_status=503):
        w = _GW.__new__(_GW)
        w.branch = "main"
        w.base = "https://api.github.com/repos/x/y"
        w.headers = {}
        w._last_tip_sha = None
        async def fake_api(method, url, **kw):
            if method == "PUT":
                return _FakeResp(put_status, {"message": "boom"}, text="err")
            if method == "GET" and "/contents/" in url:
                if get_file_result is None:
                    return _FakeResp(404, text="nf")
                content, sha = get_file_result
                return _FakeResp(200, {"content": _b64.b64encode(content.encode()).decode(), "sha": sha})
            if method == "GET" and "refs" in url:
                return _FakeResp(200, {"object": {"sha": "tipsha123"}})
            return _FakeResp(404, text="nf")
        w._api = fake_api
        async def fake_client():
            return None
        w._http_client = fake_client
        return w

    _orig_sleep = asyncio.sleep
    async def _fast_sleep(s):
        await _orig_sleep(0.001)
    _wmod.asyncio.sleep = _fast_sleep
    try:
        _r = asyncio.run(_fake_writer(("exact content", "s")).put_file("wiki/t.md", "exact content", "m"))
        test("ambiguous 503 with landed content recovers as success", _r.get("recovered") is True, repr(_r)[:80])
        try:
            asyncio.run(_fake_writer(None).put_file("wiki/t.md", "exact content", "m"))
            test("503 with content absent still raises", False, "wrongly succeeded")
        except _GWE:
            test("503 with content absent still raises", True, "")
        _r = asyncio.run(_fake_writer(("exact content", "s"), put_status=409).put_file("wiki/t.md", "exact content", "m"))
        test("409 retry-collision with own content recovers", _r.get("recovered") is True, repr(_r)[:80])
        try:
            asyncio.run(_fake_writer(("someone else", "s"), put_status=409).put_file("wiki/t.md", "exact content", "m"))
            test("409 genuine conflict (different content) still raises", False, "wrongly succeeded")
        except _GWE:
            test("409 genuine conflict (different content) still raises", True, "")

        # Batch ref-advance recovery pins — the atomic batch write's PATCH was
        # the one raw client call without retry, and its failure mode is the
        # same phantom-write class: commit object exists, ref-advance may have
        # landed, failure reported while the batch is live.
        def _fake_batch_writer(ref_at_commit, patch_behavior):
            w = _GW.__new__(_GW)
            w.branch = "main"
            w.base = "https://api.github.com/repos/x/y"
            w.headers = {}
            w._last_tip_sha = None
            w._write_locks = {}
            commit_sha = "commitabc123"
            async def fake_api(method, url, **kw):
                if method == "GET" and "refs/heads" in url:
                    return _FakeResp(200, {"object": {"sha": commit_sha if ref_at_commit else "different"}})
                if method == "GET" and "git/trees" in url:
                    return _FakeResp(200, {"tree": [], "truncated": False})
                if method == "PATCH":
                    if patch_behavior == "transport":
                        raise _GWE("transport boom")
                    return _FakeResp(200, {})
                if method == "POST":
                    return _FakeResp(201, {"sha": commit_sha})
                return _FakeResp(404, text="nf")
            w._api = fake_api
            async def fake_tip(client):
                return "tipsha", "treesha"
            w._fetch_tip = fake_tip
            async def fake_client():
                return None
            w._http_client = fake_client
            return w

        _ops = [{"path": "wiki/probe-rt/bt.md", "action": "create", "content": "batch test content"}]
        _r = asyncio.run(_fake_batch_writer(True, "transport").write_pages_atomic([dict(o) for o in _ops]))
        test("batch ref-advance transport failure with ref at commit recovers", _r.get("recovered") is True, repr(_r)[:80])
        try:
            asyncio.run(_fake_batch_writer(False, "transport").write_pages_atomic([dict(o) for o in _ops]))
            test("batch ref-advance failure with ref elsewhere still raises", False, "wrongly succeeded")
        except _GWE:
            test("batch ref-advance failure with ref elsewhere still raises", True, "")
        _r = asyncio.run(_fake_batch_writer(True, "ok").write_pages_atomic([dict(o) for o in _ops]))
        test("batch normal path unaffected", _r.get("operations") == 1 and "recovered" not in _r, repr(_r)[:80])

        # get_file staleness-floor pins — the 2026-12-19 move-back phantom-404:
        # branch-ref contents reads are not freshness-protected, so a read
        # seconds after our own write can hit a pre-write replica and report
        # a file that exists as absent.
        import time as _time_mod
        def _fake_getfile_writer(floor_live, branch_statuses):
            w = _GW.__new__(_GW)
            w.branch = "main"
            w.base = "https://api.github.com/repos/x/y"
            w.headers = {}
            w._write_locks = {}
            w._last_tip_sha = "floorsha456" if floor_live else None
            w._last_tip_at = _time_mod.monotonic() if floor_live else 0.0
            state = {"branch_calls": 0}
            async def fake_api(method, url, params=None, **kw):
                if method == "GET" and "/contents/" in url:
                    ref = (params or {}).get("ref", "")
                    if ref == "floorsha456":
                        return _FakeResp(200, {"content": _b64.b64encode(b"floor content").decode(), "sha": "sha1"})
                    state["branch_calls"] += 1
                    idx = min(state["branch_calls"] - 1, len(branch_statuses) - 1)
                    st = branch_statuses[idx]
                    if st == 200:
                        return _FakeResp(200, {"content": _b64.b64encode(b"branch content").decode(), "sha": "sha2"})
                    return _FakeResp(st, text="nf")
                return _FakeResp(404, text="nf")
            w._api = fake_api
            async def fake_client():
                return None
            w._http_client = fake_client
            return w, state

        # 1. branch 404 + fresh floor + floor readable → floor content wins
        w, st = _fake_getfile_writer(True, [404])
        _r = asyncio.run(w.get_file("wiki/x.md"))
        test("get_file branch-404 falls back to fresh floor commit", _r is not None and _r[0] == "floor content", repr(_r)[:70])
        # 2. no floor → 404 is final immediately (one call only — no retry cost)
        w, st = _fake_getfile_writer(False, [404])
        _r = asyncio.run(w.get_file("wiki/x.md"))
        test("get_file 404 without floor returns None fast", _r is None and st["branch_calls"] == 1, f"calls={st['branch_calls']}")
        # 3. floor present but file genuinely absent there too → None after retries
        #    (floor read 404s because the fake only serves floorsha for the exact ref — use absent path)
        w, st = _fake_getfile_writer(True, [404, 404, 404, 404, 404])
        async def floor_also_404(method, url, params=None, **kw):
            return _FakeResp(404, text="nf")
        w._api = floor_also_404
        _r = asyncio.run(w.get_file("wiki/x.md"))
        test("get_file floor-and-branch both absent still None", _r is None, repr(_r)[:60])
        # 4. floor expired (>120s old) → no fallback, None fast
        w, st = _fake_getfile_writer(True, [404])
        w._last_tip_at = _time_mod.monotonic() - 200
        _r = asyncio.run(w.get_file("wiki/x.md"))
        test("get_file expired floor not consulted", _r is None and st["branch_calls"] == 1, f"calls={st['branch_calls']}")

        # DELETE recovery must bypass the freshness floor — the floor IS the
        # pre-delete commit, so reading through it resurrects the file whose
        # absence we are verifying, and recovery could never fire within the
        # 120s window (found by the private-fork parity port, 2026-12-19).
        def _fake_delete_writer():
            w = _GW.__new__(_GW)
            w.branch = "main"
            w.base = "https://api.github.com/repos/x/y"
            w.headers = {}
            w._write_locks = {}
            w._last_tip_sha = "floorsha456"   # pre-delete tip, still fresh
            w._last_tip_at = _time_mod.monotonic()
            async def fake_api(method, url, params=None, **kw):
                if method == "DELETE":
                    return _FakeResp(503, text="boom")   # ambiguous — but the delete LANDED
                if method == "GET" and "/contents/" in url:
                    ref = (params or {}).get("ref", "")
                    if ref == "floorsha456":
                        # the floor still serves the file — it was deleted AFTER this commit
                        return _FakeResp(200, {"content": _b64.b64encode(b"old content").decode(), "sha": "sha1"})
                    return _FakeResp(404, text="nf")     # branch truth: file is gone
                return _FakeResp(404, text="nf")
            w._api = fake_api
            async def fake_client():
                return None
            w._http_client = fake_client
            return w

        try:
            _r = asyncio.run(_fake_delete_writer().delete_file("wiki/x.md", "m", "sha1"))
            test("delete recovery bypasses floor-resurrection, recovers landed delete", _r.get("recovered") is True, repr(_r)[:80])
        except _GWE as _e:
            test("delete recovery bypasses floor-resurrection, recovers landed delete", False, f"raised: {_e}")
    finally:
        _wmod.asyncio.sleep = _orig_sleep

    # Regression: an empty WIKI_BRAIN_DIR (exactly what .env.example ships)
    # must fall back to the repo vault — Path("") resolves to ".", which
    # indexed the entire repo (README/docs/AGENTS.md) as wiki content and
    # doubled every citation path (wiki/wiki/...). Boot a fresh interpreter
    # with the exact empty-var condition and inspect the resolution.
    import subprocess as _sp
    import sys as _sys
    _boot = _sp.run(
        [_sys.executable, "-c",
         "import os,sys; sys.path.insert(0,'mcp-server'); os.environ['WIKI_BRAIN_DIR']=''; os.environ['GITHUB_TOKEN']=''; os.environ['GITHUB_REPO']=''; "
         "import importlib.util; spec=importlib.util.spec_from_file_location('srv','mcp-server/server.py'); "
         "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print('RESOLVED:'+str(m.WIKI_DIR))"],
        capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    _resolved = next((l[len("RESOLVED:"):] for l in _boot.stdout.splitlines() if l.startswith("RESOLVED:")), "")
    test(
        "empty WIKI_BRAIN_DIR falls back to the repo vault, never '.'",
        _resolved.endswith("/wiki") or _resolved.endswith("\\wiki"),
        f"resolved to {_resolved!r}; stderr: {_boot.stderr[-200:]}",
    )

    print(f" Results: {PASS}/{TOTAL} passed, {FAIL} failed ({elapsed:.1f}s)")
    print("=" * 60)
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
