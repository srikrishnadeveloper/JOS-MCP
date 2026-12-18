# Wiki Brain — start MCP server (stdio, for Cursor / Claude Desktop)
$Root = Split-Path -Parent $PSScriptRoot
# server.py loads .env itself (handling quotes/comments/values-with-= correctly);
# anything already in the environment still wins.

Write-Host "Wiki Brain MCP — starting (server.py applies .env and defaults)"
python "$Root\mcp-server\server.py"
