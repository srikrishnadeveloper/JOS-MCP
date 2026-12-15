# Security Policy

## Supported versions

Security fixes are applied to the `main` branch. Self-hosted forks should track `main` or apply the relevant patches themselves.

## Reporting a vulnerability

Please do not disclose a vulnerability in a public issue, pull request, or discussion.

Preferred: use GitHub's private vulnerability reporting for this repository if it is available. If private reporting is not enabled, open a minimal public issue asking for a security contact **without including vulnerability details**, proof-of-concept payloads, secrets, or personal data.

When reporting privately, include:

- affected file/tool and version or commit
- impact and attack scenario
- reproduction steps
- whether write tools, HTTP transport, Notion sync, or only local stdio use are affected

## Sensitive areas

Reports are especially welcome for:

- authentication or authorization bypasses
- path traversal in wiki, folder, image, or GitHub write paths
- privacy-filter or redaction bypasses
- server-side request forgery or unsafe outbound fetches
- credential leakage in logs, errors, URLs, or responses
- destructive-write protection bypasses

## Operational hardening

For public HTTP deployments, always set `MCP_API_KEY`, keep query-token auth disabled unless a client strictly requires it, use a fine-grained GitHub token limited to the wiki repository, and do not commit `.env` files or tokens.
