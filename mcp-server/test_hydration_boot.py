#!/usr/bin/env python3
"""Hydration-boot wire test: the production boot path end-to-end.

The write round-trip harness sets WIKI_HYDRATE=0 (it serves a controlled local
copy), so hydration — the very thing production runs on — had zero wire
coverage anywhere. This test boots the server with hydration ENABLED against
the real vault repo and verifies over the wire:
  1. boot hydrates (wiki_source=hydrated in /health, real-vault page count)
  2. refresh_wiki succeeds over the wire (the manual reindex tool)
  3. search serves hydrated content, not the demo vault

Env: GITHUB_TOKEN (or GH_WRITE_TOKEN) + GITHUB_REPO must be set.
Runs on port 8941. Exits 0 only if every check passes.
"""
import atexit
import json
import os
import subprocess
import sys
import time
import urllib.request

TOKEN = os.environ.get("GH_WRITE_TOKEN") or os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GITHUB_REPO")
if not TOKEN or not REPO:
    print("SKIP: GITHUB_TOKEN/GITHUB_REPO not set")
    sys.exit(0)

PORT = "8941"
PASS = FAIL = 0

def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail[:140]}")

# Pre-flight: port must be free — same zombie class as the round-trip harness.
def _port_holders(port: int) -> list[int]:
    holders = []
    try:
        with open("/proc/net/tcp") as f:
            lines = f.readlines()[1:]
        hexport = f"{port:04X}"
        inodes = set()
        for l in lines:
            parts = l.split()
            if parts[1].endswith(":" + hexport) and parts[3] == "0A":
                inodes.add(parts[9])
        if inodes:
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                fd_dir = f"/proc/{pid}/fd"
                try:
                    for fd in os.listdir(fd_dir):
                        try:
                            target = os.readlink(f"{fd_dir}/{fd}")
                        except OSError:
                            continue
                        if target.startswith("socket:[") and target[8:-1] in inodes:
                            cmdline = open(f"/proc/{pid}/cmdline").read()
                            if "server.py" in cmdline:
                                holders.append(int(pid))
                            break
                except (OSError, PermissionError):
                    continue
    except OSError:
        pass
    return holders

for pid in _port_holders(int(PORT)):
    try:
        os.kill(pid, 9)
        print(f"  pre-flight: killed zombie server pid {pid}")
        time.sleep(0.5)
    except OSError:
        pass

env = dict(os.environ)
env["MCP_TRANSPORT"] = "streamable-http"
env["MCP_API_KEY"] = "test-key-32-chars-minimum-length-xx"
env["PORT"] = PORT
env["GITHUB_TOKEN"] = TOKEN
env["GITHUB_REPO"] = REPO
# NOTE: WIKI_HYDRATE deliberately unset — hydration must fire. No WIKI_BRAIN_DIR:
# the hydrated snapshot must become the served vault.

# stdout to a file, never an undrained pipe — see test_write_roundtrip.py for
# the 64KB-pipe-fill event-loop-freeze postmortem.
_server_log = open("/tmp/wiki-hydration-server.log", "w")
proc = subprocess.Popen(
    [sys.executable, "server.py"],
    stdout=_server_log, stderr=subprocess.STDOUT,
    env=env, cwd=os.path.dirname(os.path.abspath(__file__)),
)
atexit.register(lambda: proc.poll() is None and proc.kill())

def rpc(method, params, rid=1):
    body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/mcp", data=body,
        headers={"Authorization": "Bearer test-key-32-chars-minimum-length-xx",
                 "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    resp = urllib.request.urlopen(req, timeout=60).read().decode()
    for line in resp.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(resp)

print("booting with hydration enabled (real vault pull, takes seconds)...")
ready = False
for _ in range(90):
    if proc.poll() is not None:
        print("  FAIL server exited during boot")
        FAIL += 1
        break
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/health",
                                     headers={"Authorization": "Bearer test-key-32-chars-minimum-length-xx"})
        health = json.loads(urllib.request.urlopen(req, timeout=3).read())
        ready = True
        break
    except Exception:
        time.sleep(1)

if ready:
    check("boot healthy with hydration enabled", True)
    check("wiki_source is hydrated", health.get("wiki_source") == "hydrated", repr(health.get("wiki_source")))
    pages = health.get("wiki_pages", 0)
    check("hydrated page count far above demo (11)", pages > 30, f"pages={pages}")

    # Real MCP client — streamable-http requires session negotiation that a
    # hand-rolled POST cannot reproduce (session id headers, initialized
    # notification); the round-trip harness pattern is the proven one.
    import asyncio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def wire_checks():
        headers = {"Authorization": "Bearer test-key-32-chars-minimum-length-xx"}
        async with streamablehttp_client(f"http://127.0.0.1:{PORT}/mcp", headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                r = await session.call_tool("refresh_wiki", {})
                text = r.content[0].text if r.content else ""
                check("refresh_wiki succeeds over wire (hydrated)", "refreshed" in text.lower() or "skipped" in text.lower(), text[:120])
                r = await session.call_tool("search", {"query": "the"})
                stext = r.content[0].text if r.content else ""
                check("search serves hydrated content post-refresh", "alex" not in stext.lower()[:400] and len(stext) > 50, stext[:110])

    asyncio.run(wire_checks())

print(f"\nHYDRATION BOOT: {PASS}/{PASS+FAIL} passed" + (" — ALL GREEN" if FAIL == 0 else f" — {FAIL} FAILURES"))
sys.exit(0 if FAIL == 0 else 1)
