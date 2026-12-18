# Deploy on Render

## Quick deploy

1. Fork this repository on GitHub
2. [Render Dashboard](https://dashboard.render.com/) → **New +** → **Blueprint**
3. Connect your fork — `render.yaml` defines the service
4. Set secret env vars when prompted:
   - `MCP_API_KEY` (required — the server exits on startup without it)
   - `GITHUB_TOKEN` (optional)
   - `GITHUB_REPO` (optional)
   - `WIKI_HYDRATE=0` (only if you want the demo vault despite write creds — see below)

## Serving YOUR wiki instead of the demo

The Docker image bakes in the fictional demo wiki. Without hydration the cloud
service reads demo content no matter what the write tools target. Set:

- hydration is **on by default** whenever `GITHUB_TOKEN`+`GITHUB_REPO` are set — the real vault is pulled at startup; set `WIKI_HYDRATE=0` only to serve the demo with creds present
- `WIKI_HYDRATE_INTERVAL_MINUTES` (optional, default 30) — how often the
  running service re-pulls so edits made through other clients stay visible

Requires `GITHUB_TOKEN` + `GITHUB_REPO` (same credentials as the write tools).
Every hydration failure falls back to the baked-in wiki — startup is never
blocked.

## Service details

- **Runtime:** Docker (`Dockerfile`)
- **Port:** 8000
- **Health:** `/health`
- **MCP endpoint:** `/mcp`

## Updating wiki content on cloud

The Docker image bakes in `wiki/` at build time. To update:

1. Push markdown changes to GitHub
2. Trigger **Manual Deploy** on Render (or enable auto-deploy)

For live writes without redeploy, enable `GITHUB_TOKEN` write tools — changes commit to GitHub and appear after index reload.

## Custom domain (optional)

Render → your service → **Settings** → **Custom Domains**

Use the custom domain in ChatGPT connector URL instead of `onrender.com`.
