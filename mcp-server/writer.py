"""
GitHub-backed writer — persists wiki changes via the Contents API.

NEW HERE? Read docs/LEARNING.md first. Search this file for "# LEARN:" comments.

WHY THIS FILE EXISTS:
  On your laptop, create_page can write straight to wiki/ on disk.
  On Render (cloud), the disk is wiped on restart — so writes go to GitHub instead.
  GitHub stores the real copy; Render rebuilds from git on deploy.

SKIP IF: You only use Wiki Brain locally with Cursor (read-only works without this).

Env vars: GITHUB_TOKEN, GITHUB_REPO, GITHUB_BRANCH — see .env.example

Layers (read top to bottom):
  1. get_file / put_file / delete_file  — raw GitHub HTTP calls
  2. create_wiki_page / update_…        — one markdown file at a time
  3. create_wiki_folder / delete_…      — move or remove whole folders
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
import httpx
import json
import yaml
from datetime import datetime, timezone


log = logging.getLogger("wiki-brain.writer")


class GitHubWriteError(RuntimeError):
    """Raised when a GitHub write call fails."""


_DEFAULT_MAX_PAGE_BYTES = 512 * 1024


def _max_page_bytes() -> int:
    """Maximum UTF-8 size for one wiki page; configurable for self-hosted installs."""
    try:
        return max(1024, int(os.environ.get("WIKI_MAX_PAGE_BYTES", str(_DEFAULT_MAX_PAGE_BYTES))))
    except ValueError:
        return _DEFAULT_MAX_PAGE_BYTES


def _enforce_page_size(content: str) -> None:
    size = len(content.encode("utf-8"))
    limit = _max_page_bytes()
    if size > limit:
        raise GitHubWriteError(f"Page content is too large ({size} bytes; limit {limit} bytes)")



_FRONTMATTER_RE = re.compile(r"\A---\r?\n([\s\S]*?)\r?\n---\r?\n?")


def validate_wiki_markup(content: str) -> None:
    """Fail closed on structurally corrupt wiki markdown before publishing it."""
    if not content.startswith("---"):
        return
    match = _FRONTMATTER_RE.match(content)
    if not match:
        raise GitHubWriteError("Malformed frontmatter: missing closing --- marker")
    try:
        metadata = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise GitHubWriteError(f"Malformed YAML frontmatter: {exc}") from exc
    if metadata is not None and not isinstance(metadata, dict):
        raise GitHubWriteError("Malformed frontmatter: metadata must be a YAML mapping")
    body = content[match.end():]
    if body.lstrip().startswith("---\n") or body.lstrip().startswith("---\r\n"):
        raise GitHubWriteError("Malformed page: nested duplicate frontmatter block")

def _body_without_frontmatter(text: str) -> str:
    """Return markdown after the first frontmatter block, or the original text when absent."""
    match = re.match(r"\A---\r?\n[\s\S]*?\r?\n---\r?\n?", text)
    return text[match.end():] if match else text


def _github_api_error(method: str, path: str, response: httpx.Response) -> GitHubWriteError:
    """Build a client-safe API error while keeping details in server logs.

    Status-specific guidance matters because the caller is usually an AI agent
    deciding what to do next: a bare '409' is inscrutable, but 'the page changed
    since you read it — re-read and retry' is an actionable retry instruction.
    Response bodies stay in server logs only (they can echo request content).
    """
    # Server-log redaction (ported from private-vault hardening 2026-12-19):
    # error bodies can echo request content — including provider-shaped tokens
    # if a caller ever pastes one into page content. Logs must never become a
    # secret store.
    body = response.text[:500]
    import re as _re
    body = _re.sub(r"(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}", r"\1_[REDACTED]", body)
    log.warning("GitHub %s %s failed: %s %s", method, path, response.status_code, body)
    status = response.status_code
    base = f"GitHub {method} failed with status {status}"
    if status == 409:
        return GitHubWriteError(f"{base} — write conflict: the file changed since it was read. Re-read the page and retry the write.")
    if status == 401:
        return GitHubWriteError(f"{base} — bad credentials: check GITHUB_TOKEN.")
    if status == 403:
        return GitHubWriteError(f"{base} — forbidden: token lacks Contents write permission or rate limit hit.")
    if status == 404:
        return GitHubWriteError(f"{base} — not found: the file or repo path does not exist (or the token can't see it).")
    if status == 422:
        return GitHubWriteError(f"{base} — validation failed: the request was malformed for this repo state.")
    return GitHubWriteError(base)


class _ReentrantAsyncLock:
    """asyncio.Lock that the owning task may re-acquire.

    Write operations nest: move_page forwards into rename_page, atomic retries
    recurse into the same operation. A plain lock would deadlock those paths;
    this one tracks the owning task and lets it pass through.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    async def acquire(self) -> None:
        task = asyncio.current_task()
        if self._owner is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    def release(self) -> None:
        task = asyncio.current_task()
        if self._owner is not task:
            raise RuntimeError("write lock released by non-owner")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()


_WRITE_GENERATION = 0


def write_generation() -> int:
    """Monotonic count of write operations begun against the vault.

    The rehydrate loop snapshots this before pulling a fresh tarball and
    compares after: if it moved, writes landed mid-pull and the snapshot is
    already stale — the swap must be skipped or those writes vanish from the
    in-memory index until the next cycle (writes are memory-first in the live
    engine, but a wholesale engine swap discards that). Incremented at write
    START, conservatively: a failed write costs one skipped refresh cycle,
    which is trivial next to serving a write-losing swap.
    """
    return _WRITE_GENERATION


def _bump_write_generation() -> None:
    global _WRITE_GENERATION
    _WRITE_GENERATION += 1


def _serialized(method):
    """Serialize writer mutations per event loop — see GitHubWriter._write_lock."""
    import functools

    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with self._write_lock():
            return await method(self, *args, **kwargs)

    return wrapper


class GitHubWriter:
    """Async wrapper around GitHub Contents API for wiki file operations."""

    def __init__(self, token: str, repo: str, branch: str = "main"):
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        self.branch = branch
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "wiki-brain-mcp",
        }
        self.base = f"https://api.github.com/repos/{repo}"
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._write_locks: dict[int, _ReentrantAsyncLock] = {}
        self._last_tip_sha: str | None = None
        self._last_tip_at: float = 0.0  # time.monotonic() when the floor was set

    def _write_lock(self) -> _ReentrantAsyncLock:
        """One serialization point per event loop — concurrent write calls from
        the same process otherwise interleave their read-modify-write sequences
        and conflict with THEMSELVES (409s the user never caused). Cross-process
        conflicts still surface normally; this only removes self-inflicted ones."""
        loop = asyncio.get_running_loop()
        key = id(loop)
        if key not in self._write_locks:
            self._write_locks[key] = _ReentrantAsyncLock()
        return self._write_locks[key]

    async def _http_client(self) -> httpx.AsyncClient:
        """Reuse one client per writer/event loop so GitHub calls share TLS connections."""
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(headers=self.headers, timeout=20)
            self._client_loop = loop
        return self._client

    async def _api(self, method: str, url: str, **kwargs) -> httpx.Response:
        """One GitHub API request with retry on transient upstream failure.

        GitHub 5xx responses and transport errors are transient by definition —
        the request almost never executed — so retrying with short backoff
        eliminates most user-visible failures at the source instead of letting
        one blip cascade through a write sequence (observed 2026-12-18: a single
        503 on append poisoned a whole write round-trip). 4xx returns
        immediately since it is deterministic. At-least-once is already the
        writer's delivery tradeoff: a retried write whose first attempt actually
        landed surfaces as a conflict, it does not corrupt.
        """
        client = await self._http_client()
        response = None
        for attempt in range(3):
            try:
                response = await client.request(method, url, **kwargs)
            except httpx.TransportError as e:
                if attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                raise GitHubWriteError(f"GitHub {method} failed: transport error after 3 attempts ({e})") from e
            if response.status_code in (500, 502, 503, 504) and attempt < 2:
                log.info("GitHub %s transient %s — retrying (attempt %d)", method, response.status_code, attempt + 1)
                await asyncio.sleep(0.6 * (attempt + 1))
                continue
            return response
        return response

    async def _ref_points_at(self, sha: str) -> bool | None:
        """True if the branch ref currently points at sha, False if it points
        elsewhere, None if the check itself failed. Used to disambiguate a
        transport-failed ref advance: the PATCH may have landed server-side
        even though we never saw the response."""
        try:
            r = await self._api("GET", f"{self.base}/git/refs/heads/{self.branch}",
                headers=self.headers, timeout=15)
            if r.status_code != 200:
                return None
            return str((r.json().get("object") or {}).get("sha") or "") == sha
        except Exception:
            return None

    async def _advance_ref(self, new_commit_sha: str) -> httpx.Response:
        """PATCH the branch ref to a commit we just created, with transport
        retry (via _api) and exact-ref ambiguity recovery.

        The ref PATCH is the only externally visible mutation of an atomic
        write — every tree/commit object before it is garbage-collectible. But
        a bare client.patch had two holes: no transport retry (one blip failed
        the whole op, orphaning the commit), and maximal ambiguity on
        transport exhaustion (the PATCH may have landed — reporting failure
        while the write is live diverges memory from reality). Recovery here
        is cheap and exact: the ref either points at our commit or it does
        not. Returns the final response on the non-error path; raises
        GitHubWriteError only when failure is genuine."""
        try:
            return await self._api("PATCH", f"{self.base}/git/refs/heads/{self.branch}",
                json={"sha": new_commit_sha},
                headers=self.headers,
                timeout=20,
            )
        except GitHubWriteError:
            landed = await self._ref_points_at(new_commit_sha)
            if landed:
                log.warning("[writer] ref advance transport-failed but ref verified at %s — recovered as success", new_commit_sha[:8])
                self._last_tip_sha = new_commit_sha
                self._last_tip_at = time.monotonic()

                class _Recovered:
                    status_code = 200
                    text = ""
                    def json(self):
                        return {"object": {"sha": new_commit_sha}}
                return _Recovered()  # type: ignore[return-value]
            raise

    # -------------------------------------------------------------------
    # Low-level GitHub API
    # LEARN: Every file on GitHub has a SHA (version id). You must send the SHA
    #        when updating or deleting, or GitHub rejects the change.
    # -------------------------------------------------------------------

    async def get_file(self, path: str, use_floor: bool = True) -> tuple[str, str] | None:
        """Fetch file text + SHA. SHA is required for updates/deletes (optimistic locking).

        Staleness rule: a branch-ref 404 within seconds of our own write is
        suspect — the contents API is served through eventually-consistent
        replicas that can lag a just-landed commit (observed live 2026-12-19:
        move-back committed, then update_page_meta's read hit a pre-move
        replica and reported 'page not found' for a file that existed).
        When the floor is fresh we fall back to reading at the immutable floor
        commit: either the replica has that commit (correct answer) or it
        404s/422s the ref itself, in which case we retry the branch read.
        The floor expires after 120s — beyond replica-lag windows a 404 is
        genuine (e.g. a concurrent delete) and must not be overridden."""
        client = await self._http_client()
        r = await self._api("GET", f"{self.base}/contents/{path}",
            params={"ref": self.branch},
            headers=self.headers,
            timeout=20,
        )
        floor = self._last_tip_sha
        floor_fresh = use_floor and bool(floor) and (time.monotonic() - self._last_tip_at) < 120
        if r.status_code == 404 and floor_fresh:
            for attempt in range(4):
                fr = await self._api("GET", f"{self.base}/contents/{path}",
                    params={"ref": floor},
                    headers=self.headers,
                    timeout=20,
                )
                if fr.status_code == 200:
                    data = fr.json()
                    content = base64.b64decode(data["content"]).decode("utf-8")
                    return content, data["sha"]
                # floor commit not yet on this replica — retry the branch read
                await asyncio.sleep(0.6 * (attempt + 1))
                r = await self._api("GET", f"{self.base}/contents/{path}",
                    params={"ref": self.branch},
                    headers=self.headers,
                    timeout=20,
                )
                if r.status_code == 200:
                    break
            if r.status_code == 404:
                return None
        elif r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise _github_api_error("GET", path, r)
        data = r.json()
        content = base64.b64decode(data["content"]).decode("utf-8")
        return content, data["sha"]

    async def get_file_history(self, path: str, limit: int = 10) -> list[dict]:
        """Commit history for one file — the git-backed time dimension of the wiki.
        Read-only; uses the same token as writes. Newest first."""
        _check_repo_path(path)
        client = await self._http_client()
        r = await self._api("GET", f"{self.base}/commits",
            params={"path": path, "sha": self.branch, "per_page": min(max(limit, 1), 50)},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code >= 400:
            raise _github_api_error("GET", f"commits?path={path}", r)
        out = []
        for c in r.json():
            commit = c.get("commit", {})
            out.append({
                "sha": c.get("sha", "")[:10],
                "date": (commit.get("committer") or {}).get("date", ""),
                "message": (commit.get("message") or "").split("\n", 1)[0][:120],
                "url": c.get("html_url", ""),
            })
        return out

    async def get_file_at_ref(self, path: str, ref: str) -> str | None:
        """File content at a specific commit/branch/tag — time-travel reads.
        A page's past content is part of its history; privacy gates apply at
        the tool layer exactly as for current reads."""
        _check_repo_path(path)
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", ref or ""):
            raise GitHubWriteError(f"invalid ref: {ref!r}")
        client = await self._http_client()
        r = await self._api("GET", f"{self.base}/contents/{path}",
            params={"ref": ref},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise _github_api_error("GET", f"{path}@{ref}", r)
        return base64.b64decode(r.json()["content"]).decode("utf-8")

    @_serialized
    async def _fetch_tip(self, client: httpx.AsyncClient) -> tuple[str, str]:
        """GET the branch tip, retrying through GitHub read-replica lag.

        After our own write the ref IS at least at our commit — a read showing
        anything older is a stale replica, not reality. Dependent git-data
        operations (move-then-move-back within seconds) otherwise build on a
        pre-write tree and fail with phantom 'not found' / 'already exists'
        errors — observed live in the write round-trip. When the fetched sha
        differs from our last write, the compare API decides: 'ahead' means the
        fetched tip is BEHIND our own commit (stale — retry); anything else
        means it includes or has diverged from our commit (accept as reality).
        """
        for attempt in range(6):
            r = await self._api("GET", f"{self.base}/commits/{self.branch}", headers=self.headers, timeout=20)
            if r.status_code >= 400:
                raise _github_api_error("GET", f"commits/{self.branch}", r)
            tip = r.json()
            sha = tip["sha"]
            tree_sha = tip["commit"]["tree"]["sha"]
            floor = self._last_tip_sha
            if not floor or sha == floor:
                return sha, tree_sha
            cr = await self._api("GET", f"{self.base}/compare/{sha}...{floor}", headers=self.headers, timeout=20)
            if cr.status_code == 200 and cr.json().get("status") in ("behind", "diverged"):
                # decisive: the fetched tip includes our commit (or reality moved on) — accept
                return sha, tree_sha
            if cr.status_code == 200 and cr.json().get("status") in ("ahead", "identical"):
                # our own commit is strictly ahead of the fetched tip — replica lag
                await asyncio.sleep(0.7 * (attempt + 1))
                continue
            # inconclusive — compare hit a lagging replica itself (404/error)
            # exactly when our commit is too new for it; accepting here would
            # leak the stale tip the floor exists to catch
            await asyncio.sleep(0.7 * (attempt + 1))
            continue
        raise GitHubWriteError(
            "GitHub branch-tip reads persistently stale (behind our own commit after retries) — retry the operation"
        )

    async def _ref_at(self, commit_sha: str) -> bool:
        """Is the branch ref currently at exactly this commit? Retries through
        replica lag — a just-advanced ref may read stale for seconds."""
        for attempt in range(4):
            try:
                r = await self._api(
                    "GET", f"{self.base}/git/refs/heads/{self.branch}",
                    headers=self.headers, timeout=15,
                )
                if r.status_code == 200:
                    current = str((r.json().get("object") or {}).get("sha") or "")
                    if current == commit_sha:
                        return True
                    # refs only move forward under force=False — if the ref is
                    # PAST our commit the batch outcome is also achieved, but
                    # that state is indistinguishable from someone else's later
                    # commit, so exact-match only: conservative and correct.
                    return False
            except GitHubWriteError:
                pass
            await asyncio.sleep(0.7 * (attempt + 1))
        return False

    async def _verify_write_landed(self, path: str, content: str) -> dict | None:
        """Resolve an ambiguous PUT failure: is our exact content already at path?

        A PUT that fails with a transport error, an exhausted 5xx, or a
        conflict MAY still have landed server-side (the response was lost, or
        the failure is our own retried attempt colliding with the first one).
        Reporting failure then is the worst outcome — GitHub has the write,
        session memory never updates, and the user is told it failed (observed
        shape in the 2026-12-18 503 cascade). Blob content is content-derived,
        so a byte-exact match means the write outcome is achieved regardless of
        which attempt landed it; a mismatch means genuine conflict/failure and
        the original error stands. Retries through contents-API replica lag.
        Returns a synthesized put_file-shaped success dict, or None."""
        for attempt in range(4):
            try:
                got = await self.get_file(path)
            except GitHubWriteError:
                got = None
            if got is not None and got[0] == content:
                tip_sha = ""
                try:
                    r = await self._api(
                        "GET", f"{self.base}/git/refs/heads/{self.branch}",
                        headers=self.headers, timeout=15,
                    )
                    if r.status_code == 200:
                        tip_sha = str((r.json().get("object") or {}).get("sha") or "")
                except Exception:
                    pass
                return {
                    "content": {"path": path},
                    "commit": {"sha": tip_sha},
                    "written_content": content,
                    "recovered": True,
                }
            await asyncio.sleep(0.8 * (attempt + 1))
        return None

    async def put_file(
        self,
        path: str,
        content: str,
        message: str,
        sha: str | None = None,
    ) -> dict:
        _bump_write_generation()
        """Create (no sha) or update (with sha) a file. Content is base64-encoded for the API."""
        _check_repo_path(path)
        body = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": self.branch,
        }
        if sha:
            body["sha"] = sha
        client = await self._http_client()
        try:
            r = await self._api("PUT", f"{self.base}/contents/{path}",
                headers=self.headers,
                json=body,
                timeout=30,
            )
        except GitHubWriteError:
            # transport exhausted — maximally ambiguous: the commit may have landed
            recovered = await self._verify_write_landed(path, content)
            if recovered is not None:
                if recovered["commit"]["sha"]:
                    self._last_tip_sha = recovered["commit"]["sha"]
                    self._last_tip_at = time.monotonic()
                log.warning("[writer] PUT %s transport-failed but content verified present — recovered as success", path)
                return recovered
            raise
        if r.status_code >= 400:
            if r.status_code in (409, 422) or r.status_code >= 500:
                # possibly our own first attempt landing before a retried one —
                # content-exact verification disambiguates from a genuine conflict
                recovered = await self._verify_write_landed(path, content)
                if recovered is not None:
                    if recovered["commit"]["sha"]:
                        self._last_tip_sha = recovered["commit"]["sha"]
                        self._last_tip_at = time.monotonic()
                    log.warning("[writer] PUT %s failed %s but content verified present — recovered as success", path, r.status_code)
                    return recovered
            raise _github_api_error("PUT", path, r)
        data = r.json()
        _commit = data.get("commit") or {}
        if _commit.get("sha"):
            self._last_tip_sha = _commit["sha"]
            self._last_tip_at = time.monotonic()
        # The exact payload just written IS the synchronous truth — GitHub's
        # contents API is eventually consistent for seconds after a write, so
        # callers re-reading immediately can receive pre-write content and bake
        # it into memory. Any write-path refresh must prefer this over a re-read.
        data["written_content"] = content
        return data

    @_serialized
    async def delete_file(self, path: str, message: str, sha: str) -> dict:
        _bump_write_generation()
        """Remove a file. GitHub requires the current SHA to prevent accidental overwrites."""
        _check_repo_path(path)
        client = await self._http_client()
        try:
            r = await self._api("DELETE", f"{self.base}/contents/{path}",
                headers=self.headers,
                json={"message": message, "branch": self.branch, "sha": sha},
                timeout=20,
            )
        except GitHubWriteError:
            # transport exhausted — the delete may have landed server-side.
            # Recovery is exact: the file either exists or it does not.
            probe = await self.get_file(path, use_floor=False)
            if probe is None:
                log.warning("[writer] DELETE %s transport-failed but file verified absent — recovered as success", path)
                return {"recovered": True}
            raise
        if r.status_code >= 400:
            if r.status_code in (409, 422) or r.status_code >= 500:
                # possibly our own first attempt landing before a retried one —
                # absence verification disambiguates from a genuine conflict
                probe = await self.get_file(path, use_floor=False)
                if probe is None:
                    log.warning("[writer] DELETE %s failed %s but file verified absent — recovered as success", path, r.status_code)
                    return {"recovered": True}
            raise _github_api_error("DELETE", path, r)
        data = r.json()
        _commit = data.get("commit") or {}
        if _commit.get("sha"):
            self._last_tip_sha = _commit["sha"]
            self._last_tip_at = time.monotonic()
        return data

    # -------------------------------------------------------------------
    # High-level wiki helpers (called by server.py MCP tools)
    # LEARN: Paths always look like wiki/people/jordan-friend.md (repo-relative).
    # -------------------------------------------------------------------

    @_serialized
    async def create_wiki_page(
        self,
        folder: str,
        name: str,
        content: str,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """Create a new wiki page under wiki/<folder>/<name>.md with optional frontmatter."""
        folder = folder.strip("/ ")
        # strip(" /.md") would strip a CHARACTER SET, not the suffix — it turned
        # "mahesh" into "ahesh" and "dravid" into "ravi" (the born-wrong ravi.md
        # artifact was exactly this bug). Strip whitespace/slashes first, then
        # the literal extension.
        name = name.strip(" /").removesuffix(".md")
        if not name or "/" in name or "\\" in name or ".." in folder.split("/") + [name]:
            raise GitHubWriteError(f"Invalid page path: {folder}/{name}")
        # Root-level pages live at wiki/<name>.md — a naive f-string renders an
        # empty folder as wiki//name.md, which GitHub rejects as malformed (422),
        # and the literal folder name "root" must not become a bogus wiki/root/.
        path = f"wiki/{folder}/{name}.md" if folder and folder != "root" else f"wiki/{name}.md"

        # Abort if exists
        existing = await self.get_file(path)
        if existing is not None:
            raise GitHubWriteError(f"Page already exists: {path} (use update_page)")

        # Build content with optional frontmatter
        full = _build_page(content, title, tags)
        validate_wiki_markup(full)
        _enforce_page_size(full)

        display = f"{folder}/{name}" if folder and folder != "root" else name
        return await self.put_file(path, full, f"chatgpt: create {display}")

    @_serialized
    async def update_wiki_page(
        self,
        rel_path: str,
        new_content: str,
        reason: str = "",
    ) -> dict:
        """Replace a wiki page entirely. rel_path is relative to repo root, e.g. wiki/people/jordan-friend.md."""
        _check_repo_path(rel_path)
        existing = await self.get_file(rel_path)
        if existing is None:
            raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
        current_text, sha = existing
        # Preserve frontmatter block but refresh updated_at + body metrics. If the
        # caller supplied a full frontmatter document despite the body-oriented API,
        # strip it rather than nesting a second frontmatter block.
        new_body = _body_without_frontmatter(new_content)
        if current_text.startswith("---"):
            updated_fm = _update_meta_on_write(current_text, new_body)
            # Splice new body after frontmatter — structurally, never by splitting
            # on '---' text: a yaml string value can contain that sequence.
            fm_match = _FRONTMATTER_RE.match(updated_fm)
            if fm_match:
                new_content = updated_fm[:fm_match.end()] + new_body.lstrip()
            else:
                new_content = updated_fm + new_body.lstrip()
        validate_wiki_markup(new_content)
        _enforce_page_size(new_content)
        msg = f"chatgpt: update {rel_path}"
        if reason:
            msg += f" — {reason[:120]}"
        return await self.put_file(rel_path, new_content, msg, sha=sha)

    @_serialized
    async def append_to_wiki_page(
        self,
        rel_path: str,
        content: str,
        heading: str | None = None,
    ) -> dict:
        """Append content to an existing wiki page.

        If `heading` is given, the content is inserted at the end of that section.
        If the heading doesn't exist, a new ## heading is created at the end.
        Otherwise content is appended at the very end.
        """
        msg = f"chatgpt: append to {rel_path}"
        if heading:
            msg += f" ({heading[:50]})"

        # Append is the ONE write safe to auto-retry on conflict: the result is
        # a pure function of whatever the current content is — both writers'
        # appends land, nothing is clobbered. update/replace must surface the
        # conflict instead because retrying those would destroy the other write.
        _check_repo_path(rel_path)
        for attempt in (1, 2):
            existing = await self.get_file(rel_path)
            if existing is None:
                raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
            current, sha = existing
            # Retry-safety: when a client retries after the first commit landed
            # but the response was lost, the identical block is already in the
            # page — appending again duplicates it. Substantial blocks (>40
            # chars) already present verbatim are treated as already-applied;
            # small appends are exempt because short repetitive log entries
            # are legitimate. This is the at-least-once delivery tradeoff:
            # exact-duplicate suppression beats silent corruption.
            stripped_block = content.strip()
            if len(stripped_block) > 40:
                # Region-precise dedup: a no-heading append lands at the page end,
                # so only the tail counts; a headed append lands inside that
                # section, so only that section's body counts. Whole-page matching
                # would suppress legitimate cross-section reuse of similar blocks.
                if heading:
                    section_text = _extract_section_body(current, heading) or ""
                    region = section_text
                else:
                    region = current[-(len(stripped_block) + 200):]
                if _block_present(region, stripped_block):
                    log.info("append dedup: identical block already present in %s — no-op", rel_path)
                    return {"deduplicated": True, "commit": {}, "content": {"path": rel_path}}
            new_content = _append_under_heading(current, content, heading)
            # Refresh updated_at + metrics in frontmatter; count only the markdown body,
            # not the YAML metadata block itself.
            if new_content.startswith("---"):
                new_content = _update_meta_on_write(new_content, _body_without_frontmatter(new_content))
            validate_wiki_markup(new_content)
            _enforce_page_size(new_content)
            try:
                return await self.put_file(rel_path, new_content, msg, sha=sha)
            except GitHubWriteError as e:
                if attempt == 1 and "409" in str(e):
                    log.info("append conflict on %s — retrying once against fresh state", rel_path)
                    continue
                raise

    @_serialized
    async def replace_section_in_wiki_page(
        self,
        rel_path: str,
        heading: str,
        content: str,
    ) -> dict:
        """Replace the body of one section, atomically with the usual contents-API write."""
        _check_repo_path(rel_path)
        existing = await self.get_file(rel_path)
        if existing is None:
            raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
        current, sha = existing
        new_content = _replace_section_body(current, heading, content)
        if new_content is None:
            available = [t for _, _, t in _iter_headings_fence_aware(current.splitlines())]
            hint = ", ".join(f"'{t}'" for t in available[:12]) or "(no headings in page)"
            raise GitHubWriteError(f"Section '{heading}' not found in {rel_path}. Available: {hint}")
        if new_content.startswith("---"):
            new_content = _update_meta_on_write(new_content, _body_without_frontmatter(new_content))
        validate_wiki_markup(new_content)
        _enforce_page_size(new_content)
        msg = f"chatgpt: replace section '{heading[:50]}' in {rel_path}"
        return await self.put_file(rel_path, new_content, msg, sha=sha)

    @_serialized
    async def remove_from_wiki_page(self, rel_path: str, block: str) -> dict:
        """Remove an exact line-bounded block from a page — the granular inverse of append.

        Reference-server gap (memory: delete_observations; filesystem: edit_file):
        without this, deleting one stale line meant reading and rewriting the
        whole page — token-expensive and conflict-prone. Fails closed when the
        block is absent (nothing changed) and refuses ambiguity when multiple
        line-bounded occurrences exist — the caller must supply more context.
        """
        _check_repo_path(rel_path)
        # newline-only strip: full strip() ate the first line's indentation,
        # making indented list items / nested content unmatchable — the agent
        # would re-read and retry identically forever. CRLF normalized since
        # agents on Windows pass it naturally; the vault is LF.
        stripped = block.replace("\r\n", "\n").strip("\n")
        if not stripped.strip():
            raise GitHubWriteError("Empty block — nothing to remove.")
        existing = await self.get_file(rel_path)
        if existing is None:
            raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
        current, sha = existing

        lines = current.split("\n")
        block_lines = stripped.split("\n")
        n = len(block_lines)
        hits = []
        for i in range(0, len(lines) - n + 1):
            if lines[i:i + n] == block_lines:
                hits.append(i)
        if not hits:
            raise GitHubWriteError(
                "Block not found verbatim in the page (line-exact matching) — nothing removed. "
                "Re-read the page for the current wording."
            )
        if len(hits) > 1:
            raise GitHubWriteError(
                f"Block appears {len(hits)} times verbatim — refusing to guess. "
                "Include surrounding lines to disambiguate."
            )

        start = hits[0]
        new_lines = lines[:start] + lines[start + n:]
        # collapse the seam if removal leaves 3+ consecutive blank lines
        new_body = "\n".join(new_lines)
        while "\n\n\n" in new_body:
            new_body = new_body.replace("\n\n\n", "\n\n")
        new_content = new_body

        # refresh metrics like update does — new_content is still a full
        # document (frontmatter + body minus the removed lines)
        if new_content.startswith("---"):
            body = _body_without_frontmatter(new_content)
            updated_fm = _update_meta_on_write(new_content, body)
            fm_match = _FRONTMATTER_RE.match(updated_fm)
            if fm_match:
                new_content = updated_fm[:fm_match.end()] + body.lstrip()
            else:
                new_content = updated_fm + body.lstrip()
        validate_wiki_markup(new_content)
        _enforce_page_size(new_content)
        return await self.put_file(rel_path, new_content, f"chatgpt: remove lines from {rel_path}", sha=sha)

    @_serialized
    async def edit_in_wiki_page(self, rel_path: str, block: str, replacement: str) -> dict:
        """Replace an exact line-bounded block with new content, in place — the
        filesystem reference server's edit_file for this vault.

        Without this, changing one table row or one stale sentence meant either
        a full-page rewrite (token-expensive, conflict-prone, content-loss risk)
        or remove+append (which relocates content to the end — wrong for tables
        and middle-of-page edits). Same matching discipline as remove: verbatim
        line-exact, fails closed when absent, refuses verbatim ambiguity.
        """
        _check_repo_path(rel_path)
        # newline-only strip — see remove_from_wiki_page for why
        stripped = block.replace("\r\n", "\n").strip("\n")
        if not stripped.strip():
            raise GitHubWriteError("Empty block — nothing to edit.")
        existing = await self.get_file(rel_path)
        if existing is None:
            raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
        current, sha = existing

        lines = current.split("\n")
        block_lines = stripped.split("\n")
        n = len(block_lines)
        hits = []
        for i in range(0, len(lines) - n + 1):
            if lines[i:i + n] == block_lines:
                hits.append(i)
        if not hits:
            raise GitHubWriteError(
                "Block not found verbatim in the page (line-exact matching) — nothing edited. "
                "Re-read the page for the current wording."
            )
        if len(hits) > 1:
            raise GitHubWriteError(
                f"Block appears {len(hits)} times verbatim — refusing to guess. "
                "Include surrounding lines to disambiguate."
            )

        start = hits[0]
        replacement_lines = replacement.replace("\r\n", "\n").strip("\n").split("\n") if replacement.strip() else []
        new_lines = lines[:start] + replacement_lines + lines[start + n:]
        new_content = "\n".join(new_lines)

        if new_content.startswith("---"):
            body = _body_without_frontmatter(new_content)
            updated_fm = _update_meta_on_write(new_content, body)
            fm_match = _FRONTMATTER_RE.match(updated_fm)
            if fm_match:
                new_content = updated_fm[:fm_match.end()] + body.lstrip()
            else:
                new_content = updated_fm + body.lstrip()
        validate_wiki_markup(new_content)
        _enforce_page_size(new_content)
        return await self.put_file(rel_path, new_content, f"chatgpt: edit lines in {rel_path}", sha=sha)

    @_serialized
    async def delete_wiki_page(self, rel_path: str, reason: str) -> dict:
        _check_repo_path(rel_path)
        existing = await self.get_file(rel_path)
        if existing is None:
            raise GitHubWriteError(f"Page not found on GitHub: {rel_path}")
        _, sha = existing
        return await self.delete_file(
            rel_path,
            f"chatgpt: delete {rel_path} — {reason[:120]}",
            sha=sha,
        )

    # -------------------------------------------------------------------
    # Folder operations
    # LEARN: Git doesn't have empty folders — we use a .gitkeep file as a placeholder,
    #        or create a real .md page inside the folder.
    # -------------------------------------------------------------------

    async def list_directory(self, dir_path: str) -> list[dict]:
        """List immediate children under a repo path. Returns [] when missing."""
        dir_path = dir_path.strip("/")
        client = await self._http_client()
        r = await self._api("GET", f"{self.base}/contents/{dir_path}",
            params={"ref": self.branch},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code == 404:
            return []
        if r.status_code >= 400:
            raise _github_api_error("LIST", dir_path, r)
        data = r.json()
        return [data] if isinstance(data, dict) else data

    async def _collect_files_recursive(self, dir_path: str) -> list[tuple[str, str]]:
        """Walk a directory tree — needed because folder delete/rename touches every file."""
        dir_path = dir_path.strip("/")
        found: list[tuple[str, str]] = []
        for item in await self.list_directory(dir_path):
            item_type = item.get("type")
            item_path = item.get("path", "")
            if item_type == "file" and item_path and item.get("sha"):
                found.append((item_path, item["sha"]))
            elif item_type == "dir" and item_path:
                found.extend(await self._collect_files_recursive(item_path))
        return found

    @_serialized
    async def create_wiki_folder(
        self,
        folder: str,
        *,
        index_name: str | None = None,
        index_body: str | None = None,
        index_title: str | None = None,
        index_tags: list[str] | None = None,
        reason: str = "",
    ) -> dict:
        """Create wiki/<folder>/ on GitHub.

        Without index_name: writes a .gitkeep marker so Git tracks the folder.
        With index_name: creates the first markdown page (folder path is implicit).
        """
        folder = folder.strip("/ ")
        base = f"wiki/{folder}"
        if await self.list_directory(base):
            raise GitHubWriteError(f"Folder already exists: {folder}/")

        msg = f"wiki: create folder {folder}"
        if reason:
            msg += f" — {reason[:120]}"

        if index_name:
            return await self.create_wiki_page(
                folder=folder,
                name=index_name.strip().removesuffix(".md"),
                content=index_body or "# Index\n",
                title=index_title,
                tags=index_tags,
            )

        marker_path = f"{base}/.gitkeep"
        return await self.put_file(marker_path, "# Wiki folder placeholder\n", msg)

    # ------------------------------------------------------------------
    # Atomic folder rename via the GitHub git-data API.
    #
    # The contents-API loop above moves files one at a time: a network failure
    # or rate limit mid-loop leaves the folder SPLIT across two locations —
    # some pages moved, some not — and the caller cannot tell which. The git
    # data API moves every file in ONE commit: blob SHAs are reused (no content
    # refetching, 4 API calls total regardless of file count), and the branch
    # ref only advances after the new tree and commit exist, so a failure at
    # any step leaves the repo exactly as it was.
    # ------------------------------------------------------------------

    @_serialized
    async def write_pages_atomic(
        self,
        ops: list[dict],
        message: str = "chatgpt: batch wiki write",
        _attempt: int = 1,
    ) -> dict:
        _bump_write_generation()
        """Create, update, or delete multiple wiki pages in ONE atomic commit.

        Each op: {"path": "wiki/folder/name.md", "action": "create"|"update"|"delete",
        "content": "..."} (content not needed for delete). Multi-page operations
        (ingests, reorganizations) otherwise cost N commits and N opportunities
        for a half-applied state — this lands all-or-nothing, like the folder
        atomic operations. Validates every precondition BEFORE mutating.
        """
        if not ops:
            raise GitHubWriteError("write_pages_atomic: no operations given")
        if len(ops) > 50:
            raise GitHubWriteError("write_pages_atomic: at most 50 operations per commit")
        for op in ops:
            if op.get("action") not in ("create", "update", "delete"):
                raise GitHubWriteError(f"invalid action: {op.get('action')!r}")
            p = (op.get("path") or "").strip()
            if not p.startswith("wiki/") or ".." in p.split("/"):
                raise GitHubWriteError(f"invalid path (must be wiki/...): {p!r}")
            if op["action"] in ("create", "update") and not (op.get("content") or "").strip():
                raise GitHubWriteError(f"{op['action']} requires non-empty content: {p}")

        client = await self._http_client()

        # 1. branch tip + full tree
        tip_sha, tree_sha = await self._fetch_tip(client)
        r = await self._api("GET", f"{self.base}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("GET", f"git/trees/{tree_sha}", r)
        tree_data = r.json()
        if tree_data.get("truncated"):
            raise GitHubWriteError("Repository tree too large for atomic batch write")
        existing_paths = {e.get("path") for e in tree_data.get("tree", []) if e.get("type") == "blob"}

        # 2. validate preconditions against the CURRENT tree — before any mutation
        for op in ops:
            p = op["path"]
            if op["action"] == "create" and p in existing_paths:
                raise GitHubWriteError(f"create target already exists: {p}")
            if op["action"] in ("update", "delete") and p not in existing_paths:
                raise GitHubWriteError(f"{op['action']} target does not exist: {p}")

        # 3. upload blobs for content-carrying ops
        tree_entries: list[dict] = []
        for op in ops:
            p = op["path"]
            if op["action"] == "delete":
                tree_entries.append({"path": p, "mode": "100644", "type": "blob", "sha": None})
                continue
            validate_wiki_markup(op["content"])
            _enforce_page_size(op["content"])
            # Frontmatter parity with single-page writes: batch ops long committed
            # the raw payload VERBATIM, so ingested pages carried no frontmatter at
            # all while create_page-built pages are fm-rich — and in-memory state
            # refreshed from the same bare payload (breaking any later metadata
            # operation on those pages, caught by the write round-trip). Build fm
            # for bare bodies; refresh metrics when a full document is supplied.
            final_content = op["content"]
            if final_content.startswith("---"):
                final_content = _update_meta_on_write(final_content, _body_without_frontmatter(final_content))
            else:
                final_content = _build_page(final_content, None, None)
            op["_final_content"] = final_content
            r = await self._api("POST", f"{self.base}/git/blobs",
                json={"content": final_content, "encoding": "utf-8"},
                headers=self.headers,
                timeout=20,
            )
            if r.status_code >= 400:
                raise _github_api_error("POST", "git/blobs", r)
            tree_entries.append({
                "path": p,
                "mode": "100644",
                "type": "blob",
                "sha": r.json()["sha"],
            })

        # 4. new tree + commit + ref advance
        r = await self._api("POST", f"{self.base}/git/trees",
            json={"base_tree": tree_sha, "tree": tree_entries},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/trees", r)
        new_tree_sha = r.json()["sha"]
        r = await self._api("POST", f"{self.base}/git/commits",
            json={"message": message[:250], "tree": new_tree_sha, "parents": [tip_sha]},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/commits", r)
        commit_sha = r.json()["sha"]
        try:
            r = await self._api(
                "PATCH",
                f"{self.base}/git/refs/heads/{self.branch}",
                json={"sha": commit_sha, "force": False},
                headers=self.headers,
                timeout=20,
            )
        except GitHubWriteError:
            # transport exhausted — but the commit object was already created and
            # the ref-advance MAY have landed: the batch could be live while we
            # report failure (same phantom-write class as put_file). The ref is
            # a single unambiguous pointer — verify before failing.
            if await self._ref_at(commit_sha):
                log.warning("[writer] batch ref-advance transport-failed but ref verified at our commit — recovered as success")
                self._last_tip_sha = commit_sha
                self._last_tip_at = time.monotonic()
                written_contents = {op["path"]: op.get("_final_content") for op in ops if op["action"] != "delete"}
                return {"commit": {"sha": commit_sha, "html_url": self.base.replace("api.github.com/repos", "github.com") + f"/commit/{commit_sha}"}, "operations": len(ops), "written_contents": written_contents, "recovered": True}
            raise
        if r.status_code == 422 and "fast forward" in r.text.lower() and _attempt < 3:
            # A concurrent commit landed mid-flight. Nothing was mutated — the
            # whole sequence is safe to retry because validation re-reads fresh state.
            # Unless the ref already sits at OUR commit — then the "failure" was
            # our own retried attempt colliding with the first, and the batch is live.
            if await self._ref_at(commit_sha):
                self._last_tip_sha = commit_sha
                self._last_tip_at = time.monotonic()
                written_contents = {op["path"]: op.get("_final_content") for op in ops if op["action"] != "delete"}
                return {"commit": {"sha": commit_sha, "html_url": self.base.replace("api.github.com/repos", "github.com") + f"/commit/{commit_sha}"}, "operations": len(ops), "written_contents": written_contents, "recovered": True}
            return await self.write_pages_atomic(ops, message=message, _attempt=_attempt + 1)
        if r.status_code >= 400:
            raise _github_api_error("PATCH", f"git/refs/heads/{self.branch}", r)
        self._last_tip_sha = commit_sha
        self._last_tip_at = time.monotonic()
        written_contents = {op["path"]: op.get("_final_content") for op in ops if op["action"] != "delete"}
        return {"commit": {"sha": commit_sha, "html_url": self.base.replace("api.github.com/repos", "github.com") + f"/commit/{commit_sha}"}, "operations": len(ops), "written_contents": written_contents}

    @_serialized
    async def rename_wiki_folder_atomic(
        self,
        old_folder: str,
        new_folder: str,
        reason: str = "",
        _attempt: int = 1,
    ) -> list[tuple[str, str]]:
        _bump_write_generation()
        """Move all files from wiki/<old>/ to wiki/<new>/ in a single atomic commit."""
        old_folder = old_folder.strip("/ ")
        new_folder = new_folder.strip("/ ")
        # Same wiki/-prefix tolerance as delete_wiki_folder_atomic.
        if old_folder.startswith("wiki/"):
            old_folder = old_folder[len("wiki/"):]
        if new_folder.startswith("wiki/"):
            new_folder = new_folder[len("wiki/"):]
        old_base = f"wiki/{old_folder}"
        new_base = f"wiki/{new_folder}"
        client = await self._http_client()

        # 1. branch tip commit + its tree
        tip_sha, tree_sha = await self._fetch_tip(client)

        # 2. full recursive tree — blob SHAs let us move files without refetching content
        r = await self._api("GET", f"{self.base}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("GET", f"git/trees/{tree_sha}", r)
        tree_data = r.json()
        if tree_data.get("truncated"):
            raise GitHubWriteError("Repository tree too large for atomic rename (GitHub truncated the listing)")

        entries = tree_data.get("tree", [])
        old_prefix = old_base + "/"
        moving = [e for e in entries if e.get("type") == "blob" and e.get("path", "").startswith(old_prefix)]
        if not moving:
            raise GitHubWriteError(f"Source folder not found: {old_folder}")
        new_prefix = new_base + "/"
        if any(e.get("path", "").startswith(new_prefix) or e.get("path") == new_base for e in entries):
            raise GitHubWriteError(f"Destination folder already exists: {new_folder}/")

        # 3. build the move: new paths referencing the same blobs + null-sha deletions
        tree_entries: list[dict] = []
        moved: list[tuple[str, str]] = []
        for entry in moving:
            rel = entry["path"][len(old_prefix):]
            new_path = f"{new_base}/{rel}"
            tree_entries.append({
                "path": new_path,
                "mode": entry.get("mode", "100644"),
                "type": "blob",
                "sha": entry["sha"],
            })
            tree_entries.append({
                "path": entry["path"],
                "mode": entry.get("mode", "100644"),
                "type": "blob",
                "sha": None,  # deletion
            })
            moved.append((entry["path"], new_path))

        r = await self._api("POST", f"{self.base}/git/trees",
            json={"base_tree": tree_sha, "tree": tree_entries},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/trees", r)
        new_tree_sha = r.json()["sha"]

        # 4. commit on top of the branch tip
        msg = f"wiki: rename folder {old_folder} → {new_folder}"
        if reason:
            msg += f" — {reason[:120]}"
        r = await self._api("POST", f"{self.base}/git/commits",
            json={"message": msg, "tree": new_tree_sha, "parents": [tip_sha]},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/commits", r)
        new_commit_sha = r.json()["sha"]

        # 5. advance the branch ref — the only mutation visible to the world.
        #    Everything before this step is garbage-collectible if we fail here.
        r = await self._advance_ref(new_commit_sha)
        if r.status_code >= 400:
            # Fast-forward rejection means a concurrent committer advanced the
            # branch between our tip read and this PATCH — the wiki repo is
            # shared (notion sync, manual edits, other clients), so this is a
            # normal race, not a real failure. Re-run the whole read-build-patch
            # sequence against the fresh tip; orphaned trees/commits are GC'd.
            if r.status_code == 422 and "fast forward" in r.text.lower() and _attempt < 3:
                log.info("rename conflict — retrying against fresh branch tip (attempt %d)", _attempt + 1)
                return await self.rename_wiki_folder_atomic(old_folder, new_folder, reason, _attempt + 1)
            raise _github_api_error("PATCH", f"git/refs/heads/{self.branch}", r)
        self._last_tip_sha = new_commit_sha
        self._last_tip_at = time.monotonic()
        return moved

    @_serialized
    async def rename_page_with_link_updates(
        self,
        old_path: str,
        new_path: str,
        link_rewrites: dict[str, str],
        reason: str = "",
    ) -> None:
        _bump_write_generation()
        """Rename one page and rewrite inbound links in other pages — ONE atomic commit.

        old_path/new_path: repo-relative (wiki/folder/stem.md). link_rewrites maps
        repo-relative paths of linking pages to their fully rewritten content.
        A contents-API sequence would leave either the rename done with links
        broken, or links updated pointing at a not-yet-renamed page, if any
        call failed mid-sequence — here the ref only advances when the tree
        already contains the move AND every rewrite.
        """
        if isinstance(link_rewrites, str) or not hasattr(link_rewrites, 'items'):
            raise GitHubWriteError("link_rewrites must be a dict of path -> rewritten content (got a string — check argument order)")

        client = await self._http_client()

        tip_sha, tree_sha = await self._fetch_tip(client)

        r = await self._api("GET", f"{self.base}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("GET", f"git/trees/{tree_sha}", r)
        tree_data = r.json()
        if tree_data.get("truncated"):
            raise GitHubWriteError("Repository tree too large for atomic rename (GitHub truncated the listing)")

        entries = tree_data.get("tree", [])
        by_path = {e.get("path"): e for e in entries if e.get("type") == "blob"}
        source = by_path.get(old_path)
        if source is None:
            raise GitHubWriteError(f"Page not found in tree: {old_path}")
        if new_path in by_path:
            raise GitHubWriteError(f"Destination already exists: {new_path}")
        missing = [p for p in link_rewrites if p not in by_path]
        if missing:
            raise GitHubWriteError(f"Linking page(s) missing from tree: {', '.join(missing)}")
        if old_path in link_rewrites:
            raise GitHubWriteError("Link rewrite targets the renamed page itself — rewrite under the new path")

        # create blobs for rewritten linker content
        tree_entries = []
        for path, content in link_rewrites.items():
            r = await self._api("POST", f"{self.base}/git/blobs",
                json={"content": content, "encoding": "utf-8"},
                headers=self.headers,
                timeout=20,
            )
            if r.status_code >= 400:
                raise _github_api_error("POST", "git/blobs", r)
            tree_entries.append({
                "path": path,
                "mode": by_path[path].get("mode", "100644"),
                "type": "blob",
                "sha": r.json()["sha"],
            })

        # move: same blob sha at the new path + null-sha deletion of the old
        tree_entries.append({
            "path": new_path,
            "mode": source.get("mode", "100644"),
            "type": "blob",
            "sha": source["sha"],
        })
        tree_entries.append({"path": old_path, "mode": source.get("mode", "100644"), "type": "blob", "sha": None})

        r = await self._api("POST", f"{self.base}/git/trees",
            json={"base_tree": tree_sha, "tree": tree_entries},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/trees", r)
        new_tree_sha = r.json()["sha"]

        msg = f"wiki: rename {old_path} -> {new_path}"
        if link_rewrites:
            msg += f" (+{len(link_rewrites)} link update(s))"
        if reason:
            msg += f" — {reason[:100]}"
        r = await self._api("POST", f"{self.base}/git/commits",
            json={"message": msg, "tree": new_tree_sha, "parents": [tip_sha]},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/commits", r)
        new_commit_sha = r.json()["sha"]

        r = await self._advance_ref(new_commit_sha)
        if r.status_code >= 400:
            # Unlike the folder operations this one must NOT silently retry:
            # the link-rewrite content was computed from pages as they were, and
            # a concurrent committer may have touched those same linker pages —
            # retrying would clobber their edits. Surface a retryable conflict;
            # the caller re-reads everything and rebuilds the rewrites fresh.
            if r.status_code == 422 and "fast forward" in r.text.lower():
                raise GitHubWriteError(
                    "write conflict: another commit landed during the rename — "
                    "nothing was mutated; retry the operation to rebuild against the fresh state"
                )
            raise _github_api_error("PATCH", f"git/refs/heads/{self.branch}", r)
        self._last_tip_sha = new_commit_sha
        self._last_tip_at = time.monotonic()

    @_serialized
    async def delete_wiki_folder_atomic(self, folder: str, reason: str, _attempt: int = 1) -> list[str]:
        _bump_write_generation()
        """Delete every file under wiki/<folder>/ in ONE atomic commit.

        Same split-state hazard as rename: the contents-API loop deleted files
        one at a time, so a mid-loop failure left the folder half-deleted with
        the caller unable to tell which files survived. Here the ref only
        advances once the deletion tree and commit exist.
        """
        folder = folder.strip("/ ")
        # Tolerate a wiki/-prefixed argument: sibling methods (delete_wiki_page)
        # take repo-relative paths WITH the prefix, so callers reasonably pass it
        # here too — without normalization the function looks for wiki/wiki/x and
        # reports a real folder as missing (caught by live integration test).
        if folder.startswith("wiki/"):
            folder = folder[len("wiki/"):]
        base = f"wiki/{folder}"
        client = await self._http_client()

        tip_sha, tree_sha = await self._fetch_tip(client)

        r = await self._api("GET", f"{self.base}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("GET", f"git/trees/{tree_sha}", r)
        tree_data = r.json()
        if tree_data.get("truncated"):
            raise GitHubWriteError("Repository tree too large for atomic delete (GitHub truncated the listing)")

        entries = tree_data.get("tree", [])
        prefix = base + "/"
        victims = [e for e in entries if e.get("type") == "blob" and e.get("path", "").startswith(prefix)]
        if not victims:
            raise GitHubWriteError(f"Folder not found or already empty: {folder}")

        tree_entries = [
            {
                "path": e["path"],
                "mode": e.get("mode", "100644"),
                "type": "blob",
                "sha": None,
            }
            for e in victims
        ]

        r = await self._api("POST", f"{self.base}/git/trees",
            json={"base_tree": tree_sha, "tree": tree_entries},
            headers=self.headers,
            timeout=30,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/trees", r)
        new_tree_sha = r.json()["sha"]

        msg = f"wiki: delete folder {folder}"
        if reason:
            msg += f" — {reason[:120]}"
        r = await self._api("POST", f"{self.base}/git/commits",
            json={"message": msg, "tree": new_tree_sha, "parents": [tip_sha]},
            headers=self.headers,
            timeout=20,
        )
        if r.status_code >= 400:
            raise _github_api_error("POST", "git/commits", r)
        new_commit_sha = r.json()["sha"]

        r = await self._advance_ref(new_commit_sha)
        if r.status_code >= 400:
            if r.status_code == 422 and "fast forward" in r.text.lower() and _attempt < 3:
                log.info("delete conflict — retrying against fresh branch tip (attempt %d)", _attempt + 1)
                return await self.delete_wiki_folder_atomic(folder, reason, _attempt + 1)
            raise _github_api_error("PATCH", f"git/refs/heads/{self.branch}", r)
        self._last_tip_sha = new_commit_sha
        self._last_tip_at = time.monotonic()
        return [e["path"] for e in victims]


# ------------------------------------------------------------------------
# Frontmatter builders — auto-inject title, tags, timestamps, body metrics
# ------------------------------------------------------------------------

_WIKILINK_RE    = re.compile(r"\[\[([^\]\|#]+?)(?:\#[^\]\|]+)?(?:\|[^\]]+)?\]\]")
_HASHTAG_RE     = re.compile(r"(?<!\w)#([a-zA-Z][a-zA-Z0-9_-]{1,40})")  # #hashtag in body → tag
_HEADING_RE     = re.compile(r"^#{1,6}\s+(.+)", re.MULTILINE)
_CODE_FENCE_RE  = re.compile(r"```[\s\S]*?```")


def _yaml_quote(value: object) -> str:
    """Encode a scalar as a YAML-compatible double-quoted string."""
    return json.dumps(str(value), ensure_ascii=False)


def extract_page_meta(content: str) -> dict:
    """Scan markdown body for stats stored in YAML frontmatter on write.

    Returns a dict with:
        word_count   — number of words in body
        char_count   — character count (excl. whitespace)
        wikilinks    — unique resolved [[targets]]
        hashtag_tags — unique #tags found in body
        summary      — first meaningful sentence / heading
        heading_count — number of headings
    """
    stripped = _CODE_FENCE_RE.sub("", content)  # don't count code blocks as prose

    word_count = len(re.findall(r"\b\w+\b", stripped))
    char_count = len(re.sub(r"\s", "", stripped))

    # wikilinks + headings also scan the fence-stripped text: a [[link]] or '#'
    # inside a code example is documentation, not graph edge or section structure —
    # and the yaml round-trip now bakes whatever is extracted into frontmatter.
    wikilinks = list(dict.fromkeys(
        m.group(1).strip() for m in _WIKILINK_RE.finditer(stripped)
    ))

    hashtag_tags = list(dict.fromkeys(
        m.group(1).lower() for m in _HASHTAG_RE.finditer(stripped)
    ))

    heading_count = len(_HEADING_RE.findall(stripped))

    # First non-empty, non-heading, non-code line as summary
    summary = ""
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("```") or line.startswith("---"):
            continue
        # Strip markdown noise for a clean summary
        clean = re.sub(r"[*_`\[\]()#>~]", "", line).strip()
        if len(clean) > 12:
            summary = clean[:200]
            break

    return {
        "word_count":    word_count,
        "char_count":    char_count,
        "wikilinks":     wikilinks,
        "hashtag_tags":  hashtag_tags,
        "heading_count": heading_count,
        "summary":       summary,
    }


def _build_page(
    content: str,
    title: str | None,
    tags: list[str] | None,
) -> str:
    # LEARN: When you create a page, you usually pass just the markdown body.
    #        This function wraps it with --- frontmatter --- automatically.
    """Assemble a wiki page with auto-generated rich frontmatter.

    Always injects:
        title, tags, created_at, updated_at, word_count, wikilinks, summary

    Hashtag-tags found in the body are merged into the tag list.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    content = _body_without_frontmatter(content)
    meta = extract_page_meta(content)

    # Merge explicit tags + hashtag tags, deduplicate, max 12
    merged_tags: list[str] = list(tags or [])
    for ht in meta.get("hashtag_tags", []):
        if ht not in merged_tags:
            merged_tags.append(ht)
    merged_tags = merged_tags[:12]

    # Always write frontmatter
    fm_lines = ["---"]
    if title:
        fm_lines.append(f'title: {_yaml_quote(title)}')
    if merged_tags:
        tag_list = ", ".join(_yaml_quote(t) for t in merged_tags)
        fm_lines.append(f"tags: [{tag_list}]")

    fm_lines.append(f"created_at: {now_iso}")
    fm_lines.append(f"updated_at: {now_iso}")
    # Schema-convention date fields (CLAUDE.md: created/updated as YYYY-MM-DD)
    # alongside the timestamps — reads and external tooling key on the dates.
    fm_lines.append(f"created: {now_iso[:10]}")
    fm_lines.append(f"updated: {now_iso[:10]}")

    if meta:
        fm_lines.append(f"word_count: {meta['word_count']}")
        fm_lines.append(f"char_count: {meta['char_count']}")
        fm_lines.append(f"heading_count: {meta['heading_count']}")
        if meta["wikilinks"]:
            wl_list = ", ".join(_yaml_quote(w) for w in meta["wikilinks"][:20])
            fm_lines.append(f"wikilinks: [{wl_list}]")
        if meta["summary"]:
            fm_lines.append(f'summary: {_yaml_quote(meta["summary"])}')

    fm_lines.append("---\n")
    return "\n".join(fm_lines) + content.rstrip() + "\n"


def _update_meta_on_write(current_fm_text: str, new_body: str) -> str:
    """Re-inject updated_at + recalculated metrics into existing frontmatter.

    YAML round-trip, not regex editing: the regex version replaced only the
    key LINE, so a conventional multiline list (wikilinks:\n  - a\n  - b)
    kept its orphaned continuation items and the frontmatter became
    permanently unparseable on every write — silent corruption of exactly the
    pages whose authors write careful yaml. Parsing and re-dumping preserves
    every field type and ordering; formatting normalization (quote style) is
    an acceptable price for never corrupting.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = extract_page_meta(new_body)

    match = _FRONTMATTER_RE.match(current_fm_text)
    if not match:
        return current_fm_text
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        # Already-broken frontmatter: don't make it worse by half-editing.
        return current_fm_text
    if not isinstance(data, dict):
        data = {}

    # yaml.safe_load auto-converts timestamp-like strings to datetime objects,
    # and safe_dump re-serializes them space-separated (+00:00) — silently
    # mutating the format of every timestamp field on the first write after
    # creation (created_at flipped format while updated_at stayed ISO-Z in the
    # live test). Normalize back to the canonical ISO-Z string form.
    for key, value in list(data.items()):
        if isinstance(value, datetime):
            data[key] = value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    data["updated_at"] = now_iso
    # Schema harmonization: the vault convention is `updated: YYYY-MM-DD` (per
    # CLAUDE.md) but the writer only maintained the timestamp field — pages
    # carried a stale schema date beside a fresh timestamp. Maintain both.
    data["updated"] = now_iso[:10]
    data["word_count"] = meta["word_count"]
    data["char_count"] = meta["char_count"]
    data["heading_count"] = meta["heading_count"]
    if meta["wikilinks"]:
        data["wikilinks"] = meta["wikilinks"][:20]
    else:
        # non-update when empty would leave the STALE list in place — a page
        # whose links were all edited out would carry phantom link metadata
        # (same disease as the summary staleness fixed below, one gate earlier)
        data.pop("wikilinks", None)
    # The summary describes the body — after a full replace the old sentence is
    # stale metadata masquerading as current (caught by live integration test:
    # 'old body gone' failed because the summary still quoted it).
    if meta.get("summary"):
        data["summary"] = meta["summary"]

    yaml_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return "---\n" + yaml_text + "---\n" + current_fm_text[match.end():]


def _append_under_heading(current: str, new_text: str, heading: str | None) -> str:
    if not heading:
        return current.rstrip() + "\n\n" + new_text.rstrip() + "\n"

    lines = current.splitlines()
    target = heading.lower().lstrip("# ").strip()

    insert_at = None
    headings = list(_iter_headings_fence_aware(lines))
    for idx, (i, level, heading_text_raw) in enumerate(headings):
        if heading_text_raw.lower() == target:
            # End of this section: next real heading (fences excluded) or EOF.
            # The naive char-scan used to terminate on '#' lines inside fenced
            # code — appended content landed inside the code block, corrupting both.
            following = [h for h in headings[idx + 1:]]
            insert_at = following[0][0] if following else len(lines)
            break

    if insert_at is not None:
        new_lines = lines[:insert_at] + ["", new_text.rstrip(), ""] + lines[insert_at:]
        return "\n".join(new_lines).rstrip() + "\n"

    # Heading not found — create new section at end
    return current.rstrip() + f"\n\n## {heading}\n\n" + new_text.rstrip() + "\n"


def _iter_headings_fence_aware(lines: list[str]):
    """Yield (line_index, level, text) for markdown headings, skipping fenced code.

    A `# comment` inside a ```python block is not a section heading — scanners
    that ignore fences misplace inserts and replacements in code-heavy pages.
    Handles ``` and ~~~ fences, fixed indent up to 3 spaces per CommonMark.
    """
    in_fence = False
    fence_marker = ""
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
            continue
        if in_fence:
            continue
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            text = stripped.lstrip("#").strip()
            yield i, level, text


def _check_repo_path(path: str) -> None:
    """Reject repo paths that could escape their intended directory.

    Defense in depth: tool-layer validation exists, but the writer is the last
    gate before the GitHub API — a bug or future caller must not write outside
    the wiki tree through it. (Regression-restored: lost in a wholesale copy.)
    """
    if not path or path.startswith("/") or "\\" in path:
        raise GitHubWriteError(f"Unsafe repo path: {path!r}")
    if any(seg in ("", ".", "..") for seg in path.split("/")):
        raise GitHubWriteError(f"Unsafe repo path: {path!r}")


def _block_present(region: str, block: str) -> bool:
    """Line-bounded containment, not raw substring: "- Finish report" is a
    substring of "- Finish report draft" — naive matching silently swallowed
    legitimate appends whose content prefixed longer existing lines."""
    haystack = "\n" + region.strip("\n") + "\n"
    needle = "\n" + block + "\n"
    return needle in haystack


def _extract_section_body(current: str, heading: str) -> str | None:
    """Return the body text of a headed section (same boundary rules as
    _replace_section_body), or None when the heading doesn't exist."""
    lines = current.splitlines()
    target = heading.lower().lstrip("# ").strip()
    headings = list(_iter_headings_fence_aware(lines))
    for idx, (i, level, text) in enumerate(headings):
        if text.lower() == target:
            end = len(lines)
            for j, lvl2, _ in headings[idx + 1:]:
                if lvl2 <= level:
                    end = j
                    break
            return "\n".join(lines[i + 1:end])
    return None


def _replace_section_body(current: str, heading: str, new_body: str) -> str | None:
    """Replace a section's body, keeping the heading line and any subsections intact.

    The section boundary is the next heading of the SAME-or-higher level — a
    deeper (more-#) subsection belongs to the section being replaced and is
    preserved only when it falls outside the replaced body region... no:
    replacing a section's body means the prose between the heading and the
    next same-or-higher heading; SUBSECTIONS in between are part of that
    region and are replaced along with it. Returns None when the heading
    doesn't exist — never silently creates or mistargets.
    """
    lines = current.splitlines()
    target = heading.lower().lstrip("# ").strip()
    headings = list(_iter_headings_fence_aware(lines))

    for idx, (i, level, text) in enumerate(headings):
        if text.lower() == target:
            end = len(lines)
            for j, lvl2, _ in headings[idx + 1:]:
                if lvl2 <= level:
                    end = j
                    break
            new_lines = lines[:i + 1] + ["", new_body.rstrip(), ""] + lines[end:]
            return "\n".join(new_lines).rstrip() + "\n"
    return None


# ------------------------------------------------------------------------
# Singleton — one writer per process, credentials read from env on first use
# ------------------------------------------------------------------------

_writer: GitHubWriter | None = None


def _resolve_default_branch(token: str, repo: str, fallback: str) -> str:
    """Ask GitHub for the repo's default branch instead of guessing.

    Guessing is a silent-fork bug: this writer long defaulted to "main" while
    the real vault lives on "master" — writes landed on a stale branch with
    success responses while readers (and hydration, which resolves the default
    branch correctly) never saw them. Verified live: alias-sweep commits
    invisible on master. Any resolution failure falls back rather than
    blocking writes entirely.
    """
    try:
        import urllib.request
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": "wiki-brain-writer"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            import json as _json
            return _json.loads(resp.read().decode())["default_branch"]
    except Exception:
        return fallback


def get_writer() -> GitHubWriter:
    """Lazy-init GitHubWriter from GITHUB_TOKEN / GITHUB_REPO / GITHUB_BRANCH."""
    global _writer
    if _writer is None:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        repo = os.environ.get("GITHUB_REPO", "")
        branch = os.environ.get("GITHUB_BRANCH", "").strip()
        if not branch:
            branch = _resolve_default_branch(token, repo, "main")
        if not token:
            raise GitHubWriteError(
                "GITHUB_TOKEN not set — write tools disabled. "
                "Create a fine-grained PAT with Contents: read+write on the wiki repo."
            )
        if not repo or "/" not in repo:
            raise GitHubWriteError(
                "GITHUB_REPO not set — use owner/repo (e.g. your-org/wiki-brain). "
                "See docs/GITHUB.md."
            )
        _writer = GitHubWriter(token=token, repo=repo, branch=branch)
    return _writer
