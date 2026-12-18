"""Wire-verify the stdio transport — the primary mode for Cursor/Claude Desktop.

Spawns the real server as a subprocess with no MCP_TRANSPORT (stdio default)
against a throwaway copy of the vault, then drives it through an actual MCP
client over stdin/stdout: initialize, tool listing, a real search call, and
resource listing must all work. stdio is how most desktop clients consume this
server, yet HTTP gets all the testing attention — this is the pin.

Run: python test_stdio.py
"""
import asyncio
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp = tempfile.mkdtemp()
    wiki_copy = os.path.join(tmp, "wiki")
    shutil.copytree(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wiki"),
        wiki_copy,
    )

    env = dict(os.environ)
    env.pop("MCP_TRANSPORT", None)
    env.pop("MCP_API_KEY", None)  # stdio must not demand the HTTP key
    env["WIKI_BRAIN_DIR"] = wiki_copy

    params = StdioServerParameters(
        command=sys.executable,
        args=["server.py"],
        env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                check("stdio lists tools", len(tools.tools) > 20, str(len(tools.tools)))
                r = await session.call_tool("search", {"query": "profile"})
                txt = r.content[0].text if r.content else ""
                check("stdio search returns content", len(txt) > 10)
                res = await session.list_resources()
                check("stdio lists resources", len(res.resources) >= 2)
                pr = await session.list_prompts()
                check("stdio lists prompts", len(pr.prompts) >= 4)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


asyncio.run(main())
print(f"\nSTDIO: {PASS}/{PASS+FAIL} passed" + (f" — {FAIL} FAILURES" if FAIL else ""))
sys.exit(1 if FAIL else 0)
