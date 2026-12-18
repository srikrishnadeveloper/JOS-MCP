"""Live abuse-control verification: rate limit, body limit, query-token handling.

Spawns the real server with deliberately tiny caps and verifies over real HTTP:
oversize bodies get 413, the fixed-window limiter trips at the cap with a
Retry-After header, query-string tokens are rejected by default, and /health
stays exempt. Run: python test_abuse_controls.py
"""
import subprocess, sys, time, os, signal, asyncio, shutil, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

tmp = tempfile.mkdtemp()
shutil.copytree(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wiki"), os.path.join(tmp, "wiki"))

env = dict(os.environ)
env["MCP_TRANSPORT"] = "streamable-http"
env["MCP_API_KEY"] = "test-key-32-chars-minimum-length-xx"
env["PORT"] = "8939"
env["WIKI_BRAIN_DIR"] = os.path.join(tmp, "wiki")
env["MCP_RATE_LIMIT_PER_MINUTE"] = "10"  # low cap for fast testing
env["MCP_MAX_BODY_BYTES"] = "4096"       # tiny cap for testing

proc = subprocess.Popen(
    [sys.executable, "server.py"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    env=env, cwd=os.path.dirname(os.path.abspath(__file__)),
    preexec_fn=os.setsid,
)
time.sleep(4)
assert proc.poll() is None

PASS = 0; FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  OK  {name}")
    else: FAIL += 1; print(f"  FAIL {name} {detail}")

async def run():
    import httpx, json
    headers = {"Authorization": "Bearer test-key-32-chars-minimum-length-xx",
               "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    init_msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "abuse-test", "version": "0"}}}
    async with httpx.AsyncClient() as c:
        # 1. body limit: oversize POST rejected 413
        big = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"pad": "x" * 5000,
               "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        r = await c.post("http://127.0.0.1:8939/mcp", json=big, headers=headers, timeout=10)
        check("oversize body rejected 413", r.status_code == 413, f"got {r.status_code}")

        # 2. normal-size requests pass
        r = await c.post("http://127.0.0.1:8939/mcp", json=init_msg, headers=headers, timeout=10)
        check("normal body accepted", r.status_code in (200, 201), f"got {r.status_code}")


        # 3. query token: rejected by default (tested BEFORE hammering the limiter)
        r = await c.post("http://127.0.0.1:8939/mcp?token=test-key-32-chars-minimum-length-xx",
                         json=init_msg, timeout=10)
        check("query token rejected by default", r.status_code in (401, 403), f"got {r.status_code}")

        # 4. rate limit: hammer until 429 (cap is 10/min, init already used some)
        hits = 0
        limited = False
        retry_after = None
        for i in range(20):
            r = await c.post("http://127.0.0.1:8939/mcp", json=init_msg, headers=headers, timeout=10)
            hits += 1
            if r.status_code == 429:
                limited = True
                retry_after = r.headers.get("retry-after")
                break
        check("rate limit trips at cap", limited, f"no 429 in {hits} hits")
        check("Retry-After header present", retry_after is not None)
        check("limiter tripped near configured cap", hits <= 15, f"{hits} hits before limit")

        # 5. health never rate limited or authed
        for _ in range(5):
            r = await c.get("http://127.0.0.1:8939/health", timeout=5)
        check("health exempt from rate limit", r.status_code == 200)

async def main():
    await run()
    print(f"\nABUSE CONTROLS: {PASS}/{PASS+FAIL}")

try:
    asyncio.run(main())
finally:
    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    shutil.rmtree(tmp, ignore_errors=True)
