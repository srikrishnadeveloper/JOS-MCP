"""End-to-end: server booted with WIKI_HYDRATE=1 serves the real vault over HTTP."""
import asyncio, os, subprocess, sys, time, signal

sys.path.insert(0, "/home/ubuntu/repos/JOS-MCP/mcp-server")

async def main():
    env = os.environ.copy()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_WRITE_TOKEN") or ""
    if not token:
        print("SKIP: GITHUB_TOKEN/GH_WRITE_TOKEN unset — hydration of the private vault untestable")
        return 0
    env.update({
        "MCP_TRANSPORT": "streamable-http",
        "PORT": "8943",
        "MCP_API_KEY": "test-key",
        "WIKI_HYDRATE": "1",
        "GITHUB_REPO": "srikrishnadeveloper/JOS",
        "GITHUB_TOKEN": token,
    })
    proc = subprocess.Popen(
        [sys.executable, "/home/ubuntu/repos/JOS-MCP/mcp-server/server.py"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        # wait for boot
        import httpx
        up = False
        async with httpx.AsyncClient() as c:
            for _ in range(60):
                try:
                    r = await c.get("http://127.0.0.1:8943/health")
                    if r.status_code == 200:
                        up = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(1)
        if not up:
            print("FAIL: server never came up")
            return 1
        print("server up — hydrated boot")

        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(
            "http://127.0.0.1:8943/mcp",
            headers={"Authorization": "Bearer test-key"},
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # search for something ONLY in the real vault, never in demo
                res = await session.call_tool("search", {"query": "onestopdev"})
                text = res.content[0].text
                real_vault = "onestopdev" in text.lower()
                print("real vault content served:", real_vault)
                # Probe with a term the DEMO wiki contains — if the server fell
                # back to the baked-in demo, this query returns demo pages.
                # (The previous check inspected the onestopdev results for demo
                # names, which is vacuous: a no-match result contains nothing.)
                res_demo = await session.call_tool("search", {"query": "python"})
                demo_text = res_demo.content[0].text
                demo_leak = "alex dev" in demo_text.lower() or "jordan" in demo_text.lower()
                print("demo content absent:", not demo_leak)
                if real_vault and not demo_leak:
                    print("HYDRATED HTTP E2E: PASS")
                    return 0
                print("HYDRATED HTTP E2E: FAIL")
                return 1
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)

sys.exit(asyncio.run(main()))
