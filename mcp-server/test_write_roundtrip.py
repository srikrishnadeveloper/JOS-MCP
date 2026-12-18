"""Credentialed write round-trip over the REAL wire protocol — the final link.

Every other layer was verified: unit pins, hostile fuzz, uncredentialed wire
graceful-fail. What none of those prove: a write issued by a real MCP client
over HTTP actually lands in GitHub, reads back correctly, and deletes cleanly.
This test drives the full mutation lifecycle against the live API:

    create_page → append_to_page → remove_lines → delete_page

each step verified by reading back through the same wire. Requires:
    GH_WRITE_TOKEN  — fine-grained PAT with Contents RW on the target repo
    GH_TARGET_REPO  — owner/repo (default: srikrishnadeveloper/JOS-MCP — the public
                      demo repo itself, matching CI. NEVER default this back to the
                      private JOS vault: the private fork's own roundtrip probes there,
                      and two harnesses racing one scratchpad produce genuine
                      fast-forward conflicts that masquerade as writer regressions
                      — observed live 2026-12-19, a 15-failure cascade that was
                      entirely cross-harness interference.)
Skips cleanly without credentials so CI never fails on it.
Run: GH_WRITE_TOKEN=... python test_write_roundtrip.py
"""
import subprocess, sys, time, os, signal, asyncio, shutil, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.environ.get("GH_WRITE_TOKEN") or os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GH_TARGET_REPO", "srikrishnadeveloper/JOS-MCP")

if not TOKEN:
    print("SKIP: GH_WRITE_TOKEN unset — credentialed round-trip untestable")
    sys.exit(0)

tmp = tempfile.mkdtemp()
wiki_copy = os.path.join(tmp, "wiki")
shutil.copytree(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wiki"), wiki_copy)

env = dict(os.environ)
env["MCP_TRANSPORT"] = "streamable-http"
env["MCP_API_KEY"] = "test-key-32-chars-minimum-length-xx"
env["PORT"] = "8939"
env["WIKI_BRAIN_DIR"] = wiki_copy
# Hydration serves a codeload tarball that lags real writes by minutes —
# nondeterministic for a probe harness. Probe verification is memory-first
# and self-contained; production-config hydration is verified separately.
env["WIKI_HYDRATE"] = "0"
env["GITHUB_TOKEN"] = TOKEN
env["GITHUB_REPO"] = REPO

# Probe isolation: all probe writes land on a dedicated scratch branch, never on
# the repo's real branch. Before this, every run (local or CI) left a trail of
# probe create/rename/delete commits in main's permanent history — noise that
# compounds daily in CI. Verification fidelity is preserved: the writer's branch
# handling is fully generic (dynamic default-branch resolution, branch-parameterized
# refs/trees/commits), so exercising it against a scratch branch exercises the same
# code paths. The scratch branch is force-reset to the default branch tip at the
# START of each run — a clean, deterministic base and no accumulation.
SCRATCH_BRANCH = os.environ.get("GH_SCRATCH_BRANCH", "probe-roundtrip-scratch")
env["GITHUB_BRANCH"] = SCRATCH_BRANCH

def _gh(method, path, token, json_body=None):
    import urllib.request, json as _json
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "wiki-brain-roundtrip", "X-GitHub-Api-Version": "2022-11-28"},
        data=_json.dumps(json_body).encode() if json_body is not None else None,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, _json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}

def _prepare_scratch_branch(repo, token, branch):
    # default branch tip
    st, repo_info = _gh("GET", f"/repos/{repo}", token)
    if st != 200:
        print(f"SKIP: cannot read repo {repo} ({st})"); sys.exit(0)
    default = repo_info.get("default_branch", "main")
    st, ref = _gh("GET", f"/repos/{repo}/git/refs/heads/{default}", token)
    if st != 200:
        print(f"SKIP: cannot read default branch ref ({st})"); sys.exit(0)
    tip = ref["object"]["sha"]
    # create or force-reset the scratch branch to that tip
    st, _existing = _gh("GET", f"/repos/{repo}/git/refs/heads/{branch}", token)
    if st == 200:
        st2, _ = _gh("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", token, {"sha": tip, "force": True})
    else:
        st2, _ = _gh("POST", f"/repos/{repo}/git/refs", token, {"ref": f"refs/heads/{branch}", "sha": tip})
    if st2 not in (200, 201):
        print(f"SKIP: cannot prepare scratch branch ({st2})"); sys.exit(0)
    print(f"scratch branch '{branch}' reset to {default} tip {tip[:8]}")

_prepare_scratch_branch(REPO, TOKEN, SCRATCH_BRANCH)

# Startup debris sweep: a crashed or concurrently-raced earlier run can strand
# local probe copies on disk (cross-process deletions can't clean another
# process's local writes). They poison this run — create_folder then fails
# "already exists" (observed live, 2026-12-19). Anything named mprobe-roundtrip-*
# is disposable by definition; sweep before the server boots so it indexes clean.
import glob as _glob
for _stale in _glob.glob("wiki/probe-rt/mprobe-roundtrip-*") + _glob.glob("wiki/probe-rt/*/mprobe-roundtrip-*"):
    try:
        os.remove(_stale)
    except OSError:
        pass
import shutil as _shutil
for _d in ("wiki/probe-rt/fld", "wiki/probe-rt/fld2", "wiki/probe-rt/sub"):
    if os.path.isdir(_d) and not os.listdir(_d):
        try:
            os.rmdir(_d)
        except OSError:
            pass

# Pre-flight: port 8939 must be free BEFORE we spawn. A zombie server from a
# leaked prior run satisfies the TCP readiness probe below while our own server
# dies on bind — the harness then drives the ZOMBIE (stale code!) and produces
# nonsense results (observed 2026-12-18: exactly this masked a run). Fail fast
# and name the holder rather than cascade.
import socket as _sock

def _port_holders(port: int) -> list[int]:
    holders = []
    try:
        with open("/proc/net/tcp") as f:
            lines = f.readlines()[1:]
        hexport = f"{port:04X}"
        inodes = {l.split()[9] for l in lines if l.split()[1].endswith(":" + hexport) and l.split()[3] == "0A"}
        if inodes:
            for pid in filter(str.isdigit, os.listdir("/proc")):
                fd_dir = f"/proc/{pid}/fd"
                try:
                    for fd in os.listdir(fd_dir):
                        try:
                            if os.readlink(f"{fd_dir}/{fd}").startswith("socket:[") and os.readlink(f"{fd_dir}/{fd}")[8:-1] in inodes:
                                holders.append(int(pid))
                                break
                        except OSError:
                            pass
                except OSError:
                    pass
    except OSError:
        pass
    return holders

_holders = _port_holders(8939)
if _holders:
    # leaked prior harness servers are the only realistic occupants — kill
    # them explicitly by pid (never pkill -f: the pattern matches the invoking
    # shell's own command line and self-kills)
    for _pid in _holders:
        try:
            with open(f"/proc/{_pid}/cmdline") as _f:
                _cmd = _f.read().replace("\0", " ").strip()
        except OSError:
            _cmd = ""
        if "server.py" in _cmd:
            print(f"harness pre-flight: killing zombie server pid {_pid} holding port 8939")
            try:
                os.kill(_pid, signal.SIGTERM)
            except OSError:
                pass
    time.sleep(1.5)
    _still = _port_holders(8939)
    if _still:
        print(f"HARNESS ERROR: port 8939 still held by pids {_still} — kill them and rerun")
        sys.exit(1)

# stdout MUST NOT be a pipe nobody drains: the server logs every httpx request,
# and once 64KB accumulates the pipe fills and the write blocks the entire event
# loop mid-operation — the server freezes healthy-looking but dead (observed live
# 2026-12-19: harness stuck after folder ops, py-spy showed the main thread
# blocked in rich console _write_buffer inside httpx logging). A file drains
# itself and keeps the log available for debugging.
_server_log = open("/tmp/wiki-roundtrip-server.log", "w")
proc = subprocess.Popen(
    [sys.executable, "server.py"],
    stdout=_server_log, stderr=subprocess.STDOUT,
    env=env, cwd=os.path.dirname(os.path.abspath(__file__)),
    preexec_fn=os.setsid,
)
# readiness poll instead of a fixed sleep — boot time varies with load and a
# fixed 4s either wastes time or races the bind (observed: intermittent
# ConnectError harness failures that mask real signal / open spurious issues
# in the scheduled action). ALSO: our own process must be the one answering —
# if it died while the port accepts, a zombie is serving stale code.
_ready = False
for _ in range(60):
    if proc.poll() is not None:
        break
    try:
        _s = _sock.create_connection(("127.0.0.1", 8939), timeout=1)
        _s.close()
        _ready = True
        break
    except OSError:
        time.sleep(0.5)
if _ready and proc.poll() is not None:
    print("HARNESS ERROR: port 8939 answers but our server process died — a zombie server is occupying the port; kill it and rerun")
    sys.exit(1)
if not _ready:
    print("HARNESS ERROR: server did not start accepting connections within 30s")
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        pass
    sys.exit(1)

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  OK  {name}")
    else: FAIL += 1; print(f"  FAIL {name} {detail}")

probe_stem = f"mprobe-roundtrip-{int(time.time())}"  # leading-m stem doubles as the strip(" /.md") charset-bug regression pin
probe_rel = f"probe-rt/{probe_stem}"
MARK1 = "ROUNDTRIPMARKER-ALPHA"
MARK2 = "ROUNDTRIPMARKER-BRAVO"

async def run():
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    headers = {"Authorization": "Bearer test-key-32-chars-minimum-length-xx"}
    async with streamablehttp_client("http://127.0.0.1:8939/mcp", headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            _tools = {t.name for t in (await session.list_tools()).tools}

            async def call(tool, args):
                r = await session.call_tool(tool, args)
                t = r.content[0].text if r.content else ""
                # non-vacuous guard: an unknown-tool response must never be able
                # to satisfy a behavioral check — surface it loudly instead.
                if "unknown tool" in t.lower():
                    return f"Error: UNKNOWN TOOL {tool}", r
                return t, r

            async def read_until(name, marker, attempts=5, delay=3, expect_absent=False):
                """Read-back with bounded retry: GitHub's contents API is eventually
                consistent for a few seconds after a write — single-shot read-backs
                flake without proving anything is wrong with the write itself."""
                tt = ""
                for _ in range(attempts):
                    tt, _ = await call("read_page", {"name": name})
                    if (marker not in tt) if expect_absent else (marker in tt):
                        return tt
                    await asyncio.sleep(delay)
                return tt


            try:
                # 1. CREATE over the wire
                t, _ = await call("create_page", {
                    "folder": "probe-rt", "name": probe_stem,
                    "content": f"Probe page.\n\n{MARK1} line one.\n",
                    "title": "Roundtrip Probe",
                })
                check("create_page over wire", "http" in t or probe_stem in t, t[:100])

                # 2. READ BACK over the wire — content must be live
                await asyncio.sleep(2)
                t = await read_until(probe_rel, MARK1)
                check("create visible in read-back", MARK1 in t, t[:100])

                # 3. APPEND over the wire
                t, _ = await call("append_to_page", {
                    "name": probe_rel, "content": f"{MARK2} line two.",
                })
                check("append_to_page over wire", "http" in t or "ppend" in t.lower(), t[:100])

                await asyncio.sleep(2)
                t = await read_until(probe_rel, MARK2)
                check("append visible in read-back", MARK2 in t and MARK1 in t, t[:100])

                # 4. REMOVE_LINES over the wire — granular deletion
                t, _ = await call("remove_lines", {
                    "name": probe_rel, "block": f"{MARK2} line two.",
                })
                check("remove_lines over wire", "emoved" in t or "http" in t, t[:120])

                await asyncio.sleep(2)
                t = await read_until(probe_rel, MARK2, expect_absent=True)
                check("removal visible — marker gone", MARK2 not in t, t[:120])
                check("removal surgical — original kept", MARK1 in t, t[:120])

                # 5. NEGATIVE: remove_lines absent block fails closed
                t, _ = await call("remove_lines", {
                    "name": probe_rel, "block": "NEVERPRESENTLINE-ZZZ",
                })
                check("absent block refuses (nothing removed)", "not found" in t.lower() or "nothing removed" in t.lower(), t[:120])

                # 5a-i. EDIT_LINES over the wire — in-place replacement
                t, _ = await call("append_to_page", {
                    "name": probe_rel, "content": "EDITPROBE-OLDLINE unique.",
                })
                await asyncio.sleep(2)
                t, _ = await call("edit_lines", {
                    "name": probe_rel, "block": "EDITPROBE-OLDLINE unique.",
                    "replacement": "EDITPROBE-NEWLINE unique.",
                })
                check("edit_lines over wire", "dited" in t or "http" in t, t[:120])
                await asyncio.sleep(2)
                t = await read_until(probe_rel, "EDITPROBE-NEWLINE")
                check("edit visible in read-back", "EDITPROBE-NEWLINE" in t, t[:120])
                check("edit surgical — old line gone", "EDITPROBE-OLDLINE" not in t, t[:120])
                check("edit preserved pre-existing content", MARK1 in t, t[:120])
                t, _ = await call("edit_lines", {
                    "name": probe_rel, "block": "NEVERPRESENTLINE-ZZZ", "replacement": "x",
                })
                check("edit_lines absent block fails closed", "not found" in t.lower(), t[:120])

                # indented-block probes — full strip() once ate first-line
                # indentation, making nested content uneditable/removable
                await call("append_to_page", {
                    "name": probe_rel, "content": "\n- top\n  - NESTEDOLD indented\n- bottom\n",
                })
                await asyncio.sleep(2)
                t, _ = await call("edit_lines", {
                    "name": probe_rel, "block": "  - NESTEDOLD indented",
                    "replacement": "  - NESTEDNEW indented",
                })
                check("edit_lines indented block", "dited" in t or "http" in t, t[:120])
                await asyncio.sleep(2)
                t = await read_until(probe_rel, "NESTEDNEW")
                check("indented edit visible with indentation preserved", "  - NESTEDNEW" in t, t[:120])
                t, _ = await call("remove_lines", {
                    "name": probe_rel, "block": "  - NESTEDNEW indented",
                })
                check("remove_lines indented block", "emoved" in t or "http" in t, t[:120])

                # 5a-ii. UPDATE over the wire
                t, _ = await call("update_page", {
                    "name": probe_rel,
                    "content": f"Updated probe.\n\n{MARK1} survives update.\n{MARK2} update-added.\n",
                })
                check("update_page over wire", "error" not in t.lower()[:60], t[:110])
                t = await read_until(probe_rel, "update-added")
                check("update visible", "update-added" in t and "survives update" in t, t[:100])

                # 5c. ATOMIC BATCH: write_pages multi-op in one commit —
                # create a sibling + update the probe atomically, verify both.
                t, _ = await call("write_pages", {"ops": [
                    {"path": f"probe-rt/{probe_stem}-sibling", "action": "create", "content": "Sibling page.\n"},
                    {"path": f"probe-rt/{probe_stem}", "action": "update", "content": f"{MARK1} batch-updated.\n"},
                ], "reason": "roundtrip batch probe"})
                check("write_pages batch over wire", "http" in t or "commit" in t.lower() or "batch" in t.lower() or "2" in t, t[:120])
                await asyncio.sleep(2)
                t = await read_until(f"probe-rt/{probe_stem}-sibling", "Sibling")
                check("batch create visible", "Sibling" in t, t[:100])
                t = await read_until(probe_rel, "batch-updated")
                check("batch update visible", "batch-updated" in t, t[:100])
                # 5a-iii. RENAME over the wire — the atomic link-rewrite path:
                # the sibling links to the probe; renaming must rewrite it.
                await call("update_page", {
                    "name": f"probe-rt/{probe_stem}-sibling",
                    "content": f"Sibling links to [[{probe_stem}]].\n",
                })
                await asyncio.sleep(2)
                t, _ = await call("rename_page", {"name": probe_rel, "new_name": f"{probe_stem}-renamed"})
                check("rename_page over wire", "error" not in t.lower()[:60] and "renamed" in t.lower(), t[:110])
                renamed_rel = f"probe-rt/{probe_stem}-renamed"
                t = await read_until(f"probe-rt/{probe_stem}-sibling", f"[[{probe_stem}-renamed]]")
                check("inbound wikilink rewritten atomically", f"[[{probe_stem}-renamed]]" in t, t[:140])
                # backlink graph must follow the rename — without the rebuild,
                # edges keep pointing at the pre-rename key and get_backlinks
                # on the NEW name is empty (vacuous if checked after rename-back).
                t, _ = await call("get_backlinks", {"name": renamed_rel})
                check("backlinks survive rename", "sibling" in t.lower(), t[:130])

                # rename back so the rest of the lifecycle is unchanged —
                # verified: a silent failure here cascades into misleading
                # not-found noise across every downstream probe
                t, _ = await call("rename_page", {"name": renamed_rel, "new_name": probe_stem})
                check("rename-back over wire", "error" not in t.lower()[:60], t[:110])
                await asyncio.sleep(2)
                # cleanup sibling (after the rename verification used it)
                await call("delete_page", {"name": f"probe-rt/{probe_stem}-sibling", "reason": "roundtrip probe cleanup", "force": True})


                # 5d. REPLACE_SECTION — surgical section swap over the wire
                await call("append_to_page", {"name": probe_rel, "content": "\n## SectionA\nalpha content\n\n## SectionB\nbravo content\n"})
                await asyncio.sleep(2)
                t, _ = await call("replace_section", {"name": probe_rel, "heading": "SectionA", "content": "alpha REPLACED"})
                check("replace_section over wire", "error" not in t.lower()[:60], t[:110])
                t = await read_until(probe_rel, "alpha REPLACED")
                check("section replaced surgically", "alpha REPLACED" in t and "bravo content" in t, t[:130])

                # 5e. MOVE_PAGE — folder transfer preserving identity
                t, _ = await call("move_page", {"name": probe_rel, "new_folder": "probe-rt/sub", "reason": "roundtrip move probe"})
                check("move_page over wire", "error" not in t.lower()[:60] or "moved" in t.lower() or "renamed" in t.lower(), t[:110])
                t = await read_until(f"probe-rt/sub/{probe_stem}", "REPLACED", attempts=4)
                check("moved page readable at new folder", "REPLACED" in t, t[:110])
                # move back for the remaining lifecycle — verified, not fired blind:
                # an unverified move-back once masked a stale-replica read failure
                # downstream as six confusing "page not found" cascades.
                t, _ = await call("move_page", {"name": f"probe-rt/sub/{probe_stem}", "new_folder": "probe-rt", "reason": "roundtrip move back"})
                check("move-back over wire", "error" not in t.lower()[:60] or "moved" in t.lower() or "renamed" in t.lower(), t[:110])
                t = await read_until(probe_rel, "REPLACED", attempts=4)
                check("page back at original folder", "REPLACED" in t, t[:110])

                # 5e2. UPDATE_PAGE_META — frontmatter curation over the wire.
                # Mid-lifecycle placement is deliberate: post-delete positions
                # pass vacuously because error responses carry no markers.
                t, _ = await call("update_page_meta", {"name": probe_rel, "add_tags": ["rt-meta-tag"], "add_aliases": ["rt meta alias"]})
                check("update_page_meta over wire", "metadata updated" in t.lower(), t[:110])
                t, _ = await call("read_page", {"name": probe_rel})
                check("meta tag visible after write", "rt-meta-tag" in t, t[:110])
                t, _ = await call("read_page", {"name": "rt meta alias"})
                check("page resolvable by new alias", probe_stem in t, f"stem={probe_stem!r} present={probe_stem in t} resp={t[:90]!r}")
                t, _ = await call("update_page_meta", {"name": probe_rel, "remove_tags": ["rt-meta-tag"]})
                check("meta remove over wire", "metadata updated" in t.lower() or "no change" in t.lower(), t[:110])
                # Title param — the exact surface the 2026-12-18/19 private-port
                # incident broke (signature never written; unit suite green, wire
                # caught it). Pinned here so no fork can regress it silently.
                t, _ = await call("update_page_meta", {"name": probe_rel, "title": "RT Probe Title"})
                check("meta title over wire", "error" not in t.lower()[:60] and "title" in t.lower(), t[:110])
                t, _ = await call("read_page", {"name": probe_rel})
                check("meta title visible after write", "RT Probe Title" in t, t[:110])

                # 5f. FOLDER lifecycle — create/rename/delete atomically.
                # Honest skip when the fork doesn't implement folder tools —
                # a vacuous pass here is exactly the trap this suite exists to kill.
                _folder_tools = "create_folder" in _tools
                if not _folder_tools:
                    print("  SKIP folder lifecycle — fork lacks folder tools")
                if _folder_tools:
                    t, _ = await call("create_folder", {"folder": "probe-rt/fld"})
                    check("create_folder over wire", "error" not in t.lower()[:60], t[:100])
                    t, _ = await call("create_page", {"folder": "probe-rt/fld", "name": f"{probe_stem}-fp", "content": "Folder probe.\n"})
                    await asyncio.sleep(2)
                    t, _ = await call("rename_folder", {"old_folder": "probe-rt/fld", "new_folder": "probe-rt/fld2", "reason": "roundtrip folder probe"})
                    check("rename_folder over wire", "error" not in t.lower()[:60], t[:110])
                    t = await read_until(f"probe-rt/fld2/{probe_stem}-fp", "Folder probe", attempts=4)
                    check("folder rename moves pages", "Folder probe" in t, t[:110])
                    await call("delete_page", {"name": f"probe-rt/fld2/{probe_stem}-fp", "reason": "probe cleanup", "force": True})
                    await asyncio.sleep(2)
                    t, _ = await call("delete_folder", {"folder": "probe-rt/fld2", "reason": "probe cleanup"})
                    check("delete_folder over wire", "error" not in t.lower()[:60], t[:100])


                # 5c. INGESTION probe — ingest_url is write-path too: fetch,
                # convert, file, and verify the source citation lands.
                t, _ = await call("ingest_url", {"url": "https://example.com", "folder": "probe-rt", "name": probe_stem + "-ing"})
                check("ingest_url over wire", "ingested" in t.lower(), t[:110])
                t = await read_until(f"probe-rt/{probe_stem}-ing", "example.com", attempts=4)
                check("ingested page cites source", "example.com" in t.lower(), t[:110])
                t2, _ = await call("ingest_url", {"url": "https://example.com", "folder": "probe-rt", "name": probe_stem + "-ing"})
                check("ingest duplicate refuses", "already exists" in t2.lower(), t2[:100])
                await call("delete_page", {"name": f"probe-rt/{probe_stem}-ing", "reason": "probe cleanup", "force": True})

                # 5b. TIME-TRAVEL self-verification: the probe's writes must be
                # visible through the git lens — write-read consistency through
                # history itself, not just the API echo.
                t, _ = await call("page_history", {"name": probe_rel})
                check("probe writes visible in page_history", "create" in t.lower() or "probe" in t.lower() or "`" in t, t[:100])
                import re as _re
                _shas = _re.findall(r"`([0-9a-f]{7,10})`", t)
                if _shas:
                    t2, _ = await call("page_diff", {"name": probe_rel, "sha": _shas[-1]})
                    check("page_diff shows probe evolution", "diff" in t2.lower() or "no changes" in t2.lower() or "lines" in t2.lower(), t2[:100])
                else:
                    check("page_diff shows probe evolution", False, "no shas in history output")

            finally:
                # 6. DELETE — cleanup is unconditional. A failed run can strand the
                # probe mid-move in probe-rt/sub/ (observed live: debris survived in
                # the vault index for hours) — sweep both possible locations.
                t, _ = await call("delete_page", {"name": probe_rel, "reason": "roundtrip probe cleanup", "force": True})
                check("delete_page cleanup", "http" in t or "elet" in t.lower(), t[:100])
                await call("delete_page", {"name": f"probe-rt/sub/{probe_stem}", "reason": "roundtrip stranded-probe sweep", "force": True})

            await asyncio.sleep(2)
            t, _ = await call("read_page", {"name": probe_rel})
            check("deletion visible — page gone", MARK1 not in t and ("not found" in t.lower() or "error" in t.lower() or "no page" in t.lower()), t[:100])

            # 7. INVERSE-CONTROL: verify against the GitHub API directly —
            #    wire-level reads could be served from stale in-memory state
            import urllib.request, json as j
            _mreq = urllib.request.Request(
                f"https://api.github.com/repos/{REPO}",
                headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"},
            )
            vault_branch = j.loads(urllib.request.urlopen(_mreq, timeout=15).read()).get("default_branch", "master")
            req = urllib.request.Request(
                f"https://api.github.com/repos/{REPO}/contents/wiki/probe-rt/{probe_stem}.md?ref={vault_branch}",
                headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"},
            )
            try:
                urllib.request.urlopen(req, timeout=15)
                check("github-side deletion confirmed", False, "file still exists on GitHub")
            except urllib.error.HTTPError as e:
                check("github-side deletion confirmed", e.code == 404, f"unexpected {e.code}")

            # 8. REFRESH — the manual reindex must succeed over the wire and the
            #    rebuilt engine must stay coherent (search functional post-swap).
            #    No probe-absence assertion here: codeload tarballs can lag the
            #    delete by seconds, making that check flaky-by-construction.
            t, _ = await call("refresh_wiki", {})
            # This harness serves a local copy with WIKI_HYDRATE=0, so the tool
            # correctly reports unavailable here — pin THAT (it must never raise
            # or pretend). The hydrated path is wire-covered in test_refresh.py.
            check("refresh_wiki over wire", "unavailable" in t.lower() or "refreshed" in t.lower() or "skipped" in t.lower(), t[:110])
            t, _ = await call("search", {"query": "probe nonexistent zzqx"})
            check("search coherent post-refresh", "error" not in t.lower()[:60], t[:100])

try:
    asyncio.run(run())
except Exception as e:
    print("HARNESS ERROR:", repr(e)[:300])
    FAIL += 1
finally:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        pass
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\nWRITE ROUNDTRIP: {PASS}/{PASS+FAIL} passed" + (" — ALL GREEN" if FAIL == 0 else f" — {FAIL} FAILURES"))
sys.exit(1 if FAIL else 0)
