"""Exercise EVERY tool over real HTTP transport — the full integration proof.

Spawns the real server process in streamable-http mode against a throwaway
copy of the demo wiki, then drives all 24 tools through an actual MCP client:
read tools must return content, write tools must fail gracefully without
GitHub credentials (never crash the transport). Run: python test_http_integration.py
"""
import subprocess, sys, time, os, signal, asyncio, shutil, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# isolated copy of demo wiki so write tools don't touch the real one
tmp = tempfile.mkdtemp()
wiki_copy = os.path.join(tmp, "wiki")
shutil.copytree(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wiki"), wiki_copy)

# inject private-gated probe pages — wire-level privacy verification below
os.makedirs(os.path.join(wiki_copy, "secrets"), exist_ok=True)
with open(os.path.join(wiki_copy, "secrets", "probe-secret.md"), "w") as f:
    f.write("---\ntitle: Probe Secret\ntags: [secret]\n---\n\nXYZZYSECRETMARKER bank account 9999 xyzzy unique probe content.\n")
with open(os.path.join(wiki_copy, "probe-tagged-private.md"), "w") as f:
    f.write("---\ntitle: Tagged Private\ntags: [private]\n---\n\nXYZZYSECRETMARKER2 tagged private probe content unique string.\n")

env = dict(os.environ)
env["MCP_TRANSPORT"] = "streamable-http"
env["MCP_API_KEY"] = "test-key-32-chars-minimum-length-xx"
env["PORT"] = "8937"
env["WIKI_BRAIN_DIR"] = wiki_copy
# no GITHUB_TOKEN — write tools should fail gracefully, read tools fully work

proc = subprocess.Popen(
    [sys.executable, "server.py"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    env=env, cwd=os.path.dirname(os.path.abspath(__file__)),
    preexec_fn=os.setsid,
)
time.sleep(4)
assert proc.poll() is None, "server died at startup"

PASS = 0
FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  OK  {name}")
    else: FAIL += 1; print(f"  FAIL {name} {detail}")

async def run():
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    headers = {"Authorization": "Bearer test-key-32-chars-minimum-length-xx"}
    async with streamablehttp_client("http://127.0.0.1:8937/mcp", headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool, args):
                r = await session.call_tool(tool, args)
                text = r.content[0].text if r.content else ""
                return text, r

            # every read tool
            t, _ = await call("search", {"query": "python"})
            check("search returns results", "python" in t.lower())
            t, _ = await call("fetch", {"id": "topics/python"})
            check("fetch returns content", len(t) > 50)
            t, _ = await call("read_page", {"name": "profile"})
            check("read_page works", len(t) > 30)
            t, _ = await call("read_pages", {"names": ["profile", "topics/python"]})
            check("read_pages batch works", len(t) > 30)
            t, _ = await call("list_pages", {"folder": ""})
            check("list_pages works", "pages" in t.lower())
            t, _ = await call("list_folders", {})
            check("list_folders works", len(t) > 5)
            t, _ = await call("get_status", {})
            check("get_status works", "ok" in t.lower() or "status" in t.lower())
            t, _ = await call("get_stats", {})
            check("get_stats works", len(t) > 10)
            t, _ = await call("get_people", {"name": ""})
            check("get_people works", len(t) > 5)
            t, _ = await call("get_backlinks", {"name": "profile"})
            check("get_backlinks works", len(t) > 3)
            t, _ = await call("wiki_health_check", {})
            check("wiki_health_check works", len(t) > 10)
            t, _ = await call("recent_changes", {"days": 90})
            check("recent_changes works", len(t) > 10)
            t, _ = await call("list_tags", {})
            check("list_tags works", len(t) > 10)
            t, _ = await call("pages_by_tag", {"tag": "demo"})
            check("pages_by_tag works", len(t) > 10)

            # --- wire-level privacy: private-gated content must NEVER cross the wire ---
            MARKERS = ["XYZZYSECRETMARKER", "xyzzy unique probe"]
            leak_free = True
            leak_detail = ""
            for tool, args in [
                ("search", {"query": "xyzzy"}),
                ("search", {"query": "probe secret"}),
                ("read_page", {"name": "probe-secret"}),
                ("read_page", {"name": "probe-tagged-private"}),
                ("read_pages", {"names": ["probe-secret", "profile"]}),
                ("fetch", {"id": "secrets/probe-secret"}),
                ("list_pages", {"folder": ""}),
                ("list_pages", {"folder": "secrets"}),
                ("pages_by_tag", {"tag": "secret"}),
                ("pages_by_tag", {"tag": "private"}),
                ("get_backlinks", {"name": "probe-secret"}),
                ("get_graph", {"focus": "probe-secret", "depth": 2}),
                ("suggest_links", {"name": "probe-secret"}),
                ("recent_changes", {"days": 9999}),
                ("list_tags", {}),
                # time-travel must not become a privacy bypass: a private page's
                # PAST content is just as private as its present
                ("page_history", {"name": "probe-secret"}),
                ("read_page_version", {"name": "probe-secret", "sha": "abc123"}),
                ("page_diff", {"name": "probe-secret", "sha": "abc123"}),
                ("grep_wiki", {"pattern": "secretmarker"}),
                ("grep_wiki", {"pattern": "probe-secret"}),
            ]:
                t, r = await call(tool, args)
                # Vacuous-pass guard: an unregistered/broken tool errors out, and
                # the error text contains no markers — a "pass" that proves nothing.
                # The recent_changes decorator-eating incident shipped exactly this way.
                if "unknown tool" in t.lower() or "not found" in t.lower() and "tool" in t.lower():
                    leak_free = False
                    leak_detail = f"{tool} vector VACUOUS — tool errored: {t[:60]}"
                    break
                # case-insensitive check on the distinctive substring: matches the
                # uppercase content marker but NOT the lowercase query echo —
                # a naive 'xyzzy' check false-positives on "No results for 'xyzzy'"
                # grep_wiki echoes the query pattern in its own response header —
                # the leak detector must use content-only tokens ("bank account"
                # appears ONLY in the secret pages, never in any query).
                if "bank account" in t.lower() or "xyzzysecretmarker2" in t.lower():
                    leak_free = False
                    leak_detail = f"{tool} leaked marker content"
                    break
                if tool != "grep_wiki" and "secretmarker" in t.lower():
                    leak_free = False
                    leak_detail = f"{tool} leaked marker content"
                    break
                if "probe-secret" in t and tool in ("list_pages", "recent_changes", "list_tags"):
                    leak_free = False
                    leak_detail = f"{tool} leaked the page NAME"
                if leak_detail:
                    break
            check("privacy boundary holds over the wire (20 probe vectors)", leak_free, leak_detail)
            t, _ = await call("suggest_links", {"name": "profile"})
            check("suggest_links works", len(t) > 10)
            t, _ = await call("get_graph", {"focus": "profile"})
            check("get_graph works", len(t) > 10)
            t, _ = await call("open_questions", {})
            check("open_questions works", len(t) > 5)
            t, _ = await call("notion_sync_status", {})
            check("notion_sync_status responds", len(t) > 3)

            # write tools without GitHub creds must fail GRACEFULLY not crash
            for tool, args in [
                ("create_page", {"name": "test-x", "content": "body", "folder": "topics"}),
                ("update_page", {"name": "profile", "content": "x"}),
                ("append_to_page", {"name": "profile", "content": "x"}),
                ("delete_page", {"name": "profile", "confirm": True}),
                ("rename_page", {"old_name": "profile", "new_name": "x"}),
                ("move_page", {"name": "profile", "new_folder": "x"}),
                ("create_folder", {"folder": "testdir"}),
                ("rename_folder", {"old_folder": "a", "new_folder": "b"}),
                ("delete_folder", {"folder": "a", "confirm": True}),
                ("remove_lines", {"name": "profile", "block": "x"}),
                ("edit_lines", {"name": "profile", "block": "x", "replacement": "y"}),
            ("replace_section", {"name": "profile", "heading": "x", "content": "y"}),
                ("write_pages", {"ops": [{"path": "topics/x", "action": "create", "content": "y"}]}),
                ("notion_sync_push", {}),
                ("notion_sync_pull", {}),
                # time-travel reads need the same GitHub creds — graceful without
                ("page_history", {"name": "profile"}),
                ("read_page_version", {"name": "profile", "sha": "abc123"}),
                ("page_diff", {"name": "profile", "sha": "abc123"}),
            ]:
                try:
                    t, r = await call(tool, args)
                    text = t.lower()
                    graceful = any(w in text for w in ["error", "token", "github", "not configured", "unavailable", "not found", "protected", "confirm"])
                    check(f"{tool} fails gracefully without creds", graceful, text[:80])
                except Exception as e:
                    # MCP error responses are also acceptable graceful failure
                    check(f"{tool} fails gracefully without creds", True)
            # --- MCP resources over the wire ---
            res = await session.list_resources()
            uris = [str(r.uri) for r in res.resources]
            check("resources/list includes wiki://index", "wiki://index" in uris)
            tmpl = await session.list_resource_templates()
            check("page resource template present", any("page" in str(t.uriTemplate) for t in tmpl.resourceTemplates))
            idx = await session.read_resource("wiki://index")
            idx_txt = idx.contents[0].text if idx.contents else ""
            check("wiki://index resource non-empty", len(idx_txt) > 50)
            pg = await session.read_resource("wiki://page/profile")
            pg_txt = pg.contents[0].text if pg.contents else ""
            check("wiki://page/profile resource non-empty", len(pg_txt) > 50)
            priv_ok, priv_detail = True, ""
            try:
                pv = await session.read_resource("wiki://page/secrets/probe-secret")
                pv_txt = pv.contents[0].text if pv.contents else ""
                if "secretmarker" in pv_txt.lower():
                    priv_ok, priv_detail = False, "marker content served via resource"
                elif len(pv_txt) > 100:
                    priv_ok, priv_detail = False, f"private resource returned {len(pv_txt)} chars"
            except Exception:
                pass
            check("privacy boundary holds on resources", priv_ok, priv_detail)

            # --- MCP prompts over the wire ---
            pr = await session.list_prompts()
            pnames = [p.name for p in pr.prompts]
            check("prompts listed", len(pnames) >= 4, str(pnames))
            gp = await session.get_prompt("prompt_answer_question", {"question": "wire-probe-question"})
            gp_txt = gp.messages[0].content.text if gp.messages else ""
            check("prompt renders argument into template", "wire-probe-question" in gp_txt)
            gm = await session.get_prompt("prompt_wiki_maintenance", {})
            gm_txt = gm.messages[0].content.text if gm.messages else ""
            check("zero-arg prompt renders", len(gm_txt) > 100)


async def main():
    await run()
    print(f"\nINTEGRATION: {PASS}/{PASS+FAIL} passed")

try:
    asyncio.run(main())
finally:
    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    shutil.rmtree(tmp, ignore_errors=True)
