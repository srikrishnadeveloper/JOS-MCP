"""
Wiki Brain — MCP Server
========================

WHAT THIS FILE DOES (beginner):
  Cursor/ChatGPT asks this program to "search my wiki" or "create a page".
  This file answers those requests by reading markdown files in wiki/.

NEW HERE? Read docs/LEARNING.md for the full study order.
In this file, search for "# LEARN:" comments — they explain each section.

THREE LAYERS:
  1. WikiEngine (below) — load wiki/*.md, search, find pages by name
  2. sanitize.py       — strip passwords before text goes back to the AI
  3. writer.py         — save edits to GitHub (optional; needs GITHUB_TOKEN)

HOW IT RUNS:
  Local:  python server.py  →  stdio  →  Cursor spawns this as a subprocess
  Cloud:  Docker on Render  →  HTTP   →  ChatGPT calls https://you.onrender.com/mcp

TOOLS: 20 read · 16 write · 3 notion-sync · 1 fetch · 2 resources — see README.md
  ChatGPT connectors use the `search` + `fetch` pair (OpenAI MCP schema);
  `search` returns {results:[{id,title,url}]} and `fetch` returns the full
  markdown of a page by id so ChatGPT can display and cite it.
"""

import asyncio
import hashlib
import hmac
import httpx
import ipaddress
import json
import logging
import os
import math
import regex as unicode_regex
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from dataclasses import dataclass, field
from collections import defaultdict
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import yaml
from typing_extensions import TypedDict
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

import sanitize  # local: redact passwords / financials before responses leave the server

# ---------------------------------------------------------------------------
# Configuration
# LEARN: WIKI_DIR is where your .md files live. Everything else reads from here.
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent  # opensource/ folder (parent of mcp-server/)


def _load_dotenv(path: Path) -> None:
    """Dependency-free .env loader — runs before any configuration is read.

    Previously only the shell wrappers loaded .env (and badly: `sed`-prefixed
    exports break on `$`, backticks, inline comments and spaces around `=`),
    so direct launches — exactly how Cursor/Claude Desktop spawn the server —
    silently missed every setting. Parses the common dotenv shapes: KEY=VALUE,
    optional surrounding quotes, whitespace, and unquoted inline comments.
    Never overrides variables already present in the environment.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif value and not value.startswith(("'", '"')):
            # unquoted: drop inline comments and trailing whitespace
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if key not in os.environ:
            os.environ[key] = value


_load_dotenv(_REPO_ROOT / ".env")

_WIKI_SOURCE = "baked-in"


def _demo_fingerprint(wiki_dir) -> bool:
    """Content fingerprint of the fictional demo vault — robust across renames
    of the baked-in path. The demo persona is Alex Dev."""
    try:
        idx = (wiki_dir / "index.md").read_text(encoding="utf-8", errors="replace").lower()
        if "demo wiki" in idx or "fictional" in idx:
            return True
        prof = (wiki_dir / "profile.md").read_text(encoding="utf-8", errors="replace").lower()
        return "alex dev" in prof or "alex-dev" in prof
    except Exception:
        return False


_HYDRATE_ERROR: str | None = None


def _hydrate_enabled() -> bool:
    """Opt-out hydration: active whenever write credentials exist, unless
    WIKI_HYDRATE=0 explicitly. Serving the fictional demo vault while writing
    to the real one is incoherent — the owner who set GITHUB_REPO almost
    certainly wants THAT vault served. Set =0 to evaluate the demo with creds
    present."""
    if os.environ.get("WIKI_HYDRATE", "").strip() == "0":
        return False
    return bool(os.environ.get("GITHUB_REPO", "").strip() and os.environ.get("GITHUB_TOKEN", "").strip())


def _hydrate_wiki_from_github() -> "Path | None":
    """Download the configured GitHub repo's wiki/ into a local cache dir.

    The Docker image bakes in the DEMO wiki — without hydration a cloud
    deployment serves fictional demo content no matter what the write tools
    target. When write credentials exist (GITHUB_TOKEN+GITHUB_REPO), pull the
    real vault at startup so reads and writes agree — opt-out with WIKI_HYDRATE=0.
    Every failure falls back to the baked-in wiki — hydration must never
    prevent startup.
    """
    import logging as _logging
    log = _logging.getLogger("wiki-brain.hydrate")
    global _HYDRATE_ERROR
    if not _hydrate_enabled():
        return None
    repo = os.environ.get("GITHUB_REPO", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    try:
        import io
        import tarfile
        import tempfile
        import urllib.request

        headers = {"Authorization": f"Bearer {token}", "User-Agent": "wiki-brain-hydrate"}
        # resolve the default branch — repos differ (master vs main)
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}", headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            default_branch = json.loads(resp.read().decode())["default_branch"]

        tar_url = f"https://codeload.github.com/{repo}/tar.gz/refs/heads/{default_branch}"
        req = urllib.request.Request(tar_url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            blob = resp.read()

        dest = Path(tempfile.mkdtemp(prefix="wiki-hydrated-"))
        extracted = 0
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            for member in tf.getmembers():
                # only the wiki/ subtree; strip the <repo>-<sha>/ prefix
                parts = member.name.split("/")
                if len(parts) < 2 or parts[1] != "wiki":
                    continue
                if not member.isfile() or not member.name.endswith(".md"):
                    continue
                # path traversal guard — never trust archive member names
                rel = "/".join(parts[2:])
                if not rel or ".." in rel.split("/"):
                    continue
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(member) as src, open(target, "wb") as out:
                    out.write(src.read())
                # Preserve archive mtimes — without this every file stamps at
                # extraction time, so recent_changes reports the whole vault as
                # just-changed after every 30-minute rehydrate cycle. codeload
                # tarballs carry the commit timestamp per file.
                if member.mtime:
                    os.utime(target, (member.mtime, member.mtime))
                extracted += 1
        if extracted == 0:
            _HYDRATE_ERROR = f"repo {repo} contained no wiki/*.md"
            log.warning("[hydrate] repo %s contained no wiki/*.md — using baked-in wiki", repo)
            return None
        _HYDRATE_ERROR = None  # success clears any earlier transient failure
        log.info("[hydrate] pulled %d wiki pages from %s@%s", extracted, repo, default_branch)
        return dest
    except Exception as exc:
        # error class + message only — urllib/httpx errors never echo auth headers,
        # but strip anything resembling a token defensively before exposing it.
        msg = re.sub(r"(ghp|github_pat)_[A-Za-z0-9_]+", "[redacted]", str(exc))[:200]
        _HYDRATE_ERROR = f"{type(exc).__name__}: {msg}"
        log.warning("[hydrate] failed (%s) — using baked-in wiki", _HYDRATE_ERROR)
        return None


def _carry_forward_mtimes(old_dir: "Path", new_dir: "Path") -> int:
    """Copy mtimes from the previous hydration for files whose content is
    byte-identical — codeload tarballs stamp every file at generation time,
    so without this each 30-minute rehydrate makes the whole vault look
    just-changed and recent_changes goes blind. A file whose content changed
    keeps its fresh mtime, which is the honest signal."""
    import filecmp
    carried = 0
    try:
        for new_file in new_dir.rglob("*.md"):
            rel = new_file.relative_to(new_dir)
            old_file = old_dir / rel
            if old_file.exists() and old_file.read_bytes() == new_file.read_bytes():
                stat = old_file.stat()
                os.utime(new_file, (stat.st_atime, stat.st_mtime))
                carried += 1
    except Exception:
        pass
    return carried


def _attempt_refresh() -> dict:
    """Pull the latest vault from GitHub and atomically swap the engine.

    Shared by the periodic rehydrate loop and the refresh_wiki tool.
    Returns an outcome dict: {"refreshed": bool, "pages": int, ...} with one of
    "error" / "skipped" / "rejected" set when the swap did not happen.
    Blocking IO (urllib) — callers in async context must use asyncio.to_thread.
    """
    log = logging.getLogger("wiki-brain.hydrate")
    try:
        # Snapshot the write generation before the pull: a write landing
        # mid-pull is not in the tarball, so swapping would drop it from
        # the in-memory index until the next cycle — memory-first writes
        # must not be undone by a wholesale engine swap.
        try:
            import writer as _writer_mod
            gen_before = _writer_mod.write_generation()
        except Exception:
            gen_before = None
        new_dir = _hydrate_wiki_from_github()
        if new_dir is None:
            return {"refreshed": False, "error": (_HYDRATE_ERROR or "hydration failed")}
        global WIKI_DIR, _engine, _WIKI_SOURCE
        new_engine = WikiEngine(new_dir)
        # Sanity floor: a refresh that loses more than half the vault
        # is upstream corruption or misconfiguration (wrong repo,
        # truncated archive), never a legitimate edit pattern — an
        # intentional mass delete lands at the next boot anyway.
        # Refuse the swap: stale-but-complete beats fresh-but-empty.
        current_count = len(_engine.pages) if _engine is not None else 0
        if current_count >= 20 and len(new_engine.pages) < current_count * 0.5:
            log.warning(
                "[hydrate] refresh REJECTED — new vault has %d pages vs current %d "
                "(>50%% loss). Serving existing index. If intentional, restart the service.",
                len(new_engine.pages), current_count,
            )
            import shutil as _shutil
            _shutil.rmtree(new_dir, ignore_errors=True)
            return {"refreshed": False, "rejected": f"new vault has {len(new_engine.pages)} pages vs current {current_count} (>50% loss) — refusing swap"}
        if gen_before is not None:
            try:
                if _writer_mod.write_generation() != gen_before:
                    log.info(
                        "[hydrate] refresh SKIPPED — writes landed during the pull; "
                        "the snapshot is already stale. Next cycle picks everything up."
                    )
                    import shutil as _shutil
                    _shutil.rmtree(new_dir, ignore_errors=True)
                    return {"refreshed": False, "skipped": "writes landed during the pull — snapshot already stale"}
            except Exception:
                pass
        carried = _carry_forward_mtimes(WIKI_DIR, new_dir)
        # Retire the previous hydration snapshot — every cycle
        # extracts a full vault copy into a fresh mkdtemp, and /tmp
        # persists for the service lifetime: without cleanup the disk
        # leak is 48 vault-copies per day (multi-GB per week on
        # Render). Only temp dirs we created are eligible — never
        # the baked-in image wiki or a WIKI_BRAIN_DIR override.
        old_dir = WIKI_DIR
        WIKI_DIR = new_dir
        _engine = new_engine
        try:
            if old_dir.name.startswith("wiki-hydrated-") and old_dir.is_dir():
                import shutil as _shutil
                _shutil.rmtree(old_dir, ignore_errors=True)
        except Exception:
            pass
        # A boot-time hydration failure (network blip) must not brand
        # the service demo/baked-in forever — the refresh thread
        # succeeding 30 minutes later IS hydration.
        _WIKI_SOURCE = "hydrated"
        log.info("[hydrate] refreshed vault index from GitHub (%d mtimes carried)", carried)
        return {"refreshed": True, "pages": len(new_engine.pages), "previous_pages": current_count, "mtimes_carried": carried}
    except Exception as exc:  # never kill the caller
        return {"refreshed": False, "error": type(exc).__name__}


def _start_rehydrate_thread() -> None:
    """Re-pull the vault periodically so a long-running cloud service reflects
    edits made through OTHER clients (direct GitHub edits, other sessions,
    another machine). Without this the hydrated snapshot froze at boot while
    the wiki kept evolving — reads would serve steadily staler content.
    Runs as a daemon thread: hydration is blocking IO, and the engine swap is
    an atomic global reassignment — in-flight queries finish on the old index.
    """
    if not _hydrate_enabled():
        return
    try:
        interval_min = int(os.environ.get("WIKI_HYDRATE_INTERVAL_MINUTES", "30"))
    except ValueError:
        interval_min = 30
    interval_min = max(5, interval_min)

    import threading

    def _loop() -> None:
        import time as _time
        while True:
            _time.sleep(interval_min * 60)
            outcome = _attempt_refresh()
            if outcome.get("error"):
                logging.getLogger("wiki-brain.hydrate").warning(
                    "[hydrate] refresh failed (%s) — serving existing index", outcome["error"]
                )

    threading.Thread(target=_loop, daemon=True, name="wiki-rehydrate").start()


_hydrated = _hydrate_wiki_from_github()
# An empty WIKI_BRAIN_DIR (the value .env.example ships) is NOT a valid
# override: os.environ.get returns the empty string — the default only
# applies when the var is absent — and Path("") resolves to ".", indexing
# the entire repository (README, docs, CLAUDE.md) as if it were the vault
# and doubling every citation path (wiki/wiki/...). Treat blank as unset.
_wiki_env = os.environ.get("WIKI_BRAIN_DIR", "").strip()
WIKI_DIR = _hydrated if _hydrated is not None else (
    Path(_wiki_env) if _wiki_env else _REPO_ROOT / "wiki"
)
if _hydrated is not None:
    _WIKI_SOURCE = "hydrated"
elif _demo_fingerprint(WIKI_DIR):
    # Content is content: the fingerprint must win over env-var inference —
    # render.yaml sets WIKI_BRAIN_DIR=/app/wiki pointing AT the baked demo,
    # so checking the env var first reported "custom" for fictional content.
    _WIKI_SOURCE = "demo"
    logging.getLogger("wiki-brain").warning(
        "[wiki] serving the DEMO vault (fictional Alex Dev) — set GITHUB_TOKEN+GITHUB_REPO "
        "to serve the real vault (hydration is automatic), or WIKI_BRAIN_DIR for a local one"
    )
elif os.environ.get("WIKI_BRAIN_DIR"):
    _WIKI_SOURCE = "custom"

# Keep LLM responses bounded — full pages can be fetched in chunks via search.
MAX_RESPONSE_CHARS = 12_000
SEARCH_EXCERPT_LEN = 300

# ---------------------------------------------------------------------------
# Wiki Engine — indexing, search, page retrieval
# LEARN: This is the "database" of the app — but it's just Python dicts in RAM,
#        built by scanning every .md file once at startup (and patched after writes).
# ---------------------------------------------------------------------------

# Wikilink syntax in markdown: [[mongodb]] or [[profile|Alex]]
_WIKILINK_RE = re.compile(r"\[\[([^\]\|#]+?)(?:\#[^\]\|]+)?(?:\|[^\]]+)?\]\]")
# Anchor-capturing variant: matches ONLY links with display text after the pipe.
# [[profile|Alex Dev]] is an authorial naming declaration — the wiki's own link
# graph asserting what the target page IS CALLED. That is a stronger relevance
# signal than any body-text frequency, and it is free: authors write it for
# readability, never for search.
_WIKILINK_ANCHOR_RE = re.compile(r"\[\[([^\]\|#]+?)(?:\#[^\]\|]+)?\|([^\]]+)\]\]")


_WORD_TOKEN_RE = unicode_regex.compile(r"[\p{L}\p{N}\p{M}\u200c\u200d]+")


def _word_tokens(text: str) -> list[str]:
    """Unicode-aware alphanumeric word tokens, including combining marks.

    The Unicode-property regex runs in C, preserving indexing speed while
    keeping Tamil letters/combining marks, Indic join controls, accented Latin
    text, and other multilingual writing searchable. Underscores and punctuation
    remain separators.
    """
    if not text:
        return []
    return [token for token in _WORD_TOKEN_RE.findall(text.casefold()) if len(token) >= 2]


def _fence_filtered(body: str) -> str:
    """Body with fenced code blocks removed — a [[link]] inside ```examples is
    documentation ABOUT syntax, not a graph edge."""
    out_lines: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
            continue
        if not in_fence:
            out_lines.append(line)
    return "\n".join(out_lines)


def _extract_wikilinks(body: str) -> list[str]:
    """All wikilink targets in a body, ignoring fenced code blocks.

    Scanning fences produced phantom backlinks, false broken-link reports,
    and wrong rewrite targets on rename.
    """
    return [m.group(1).strip() for m in _WIKILINK_RE.finditer(_fence_filtered(body))]


def _extract_wikilink_anchors(body: str) -> list[tuple[str, str]]:
    """(target, anchor) pairs for links carrying display text, fences ignored."""
    return [(m.group(1).strip(), m.group(2).strip()) for m in _WIKILINK_ANCHOR_RE.finditer(_fence_filtered(body))]


def _casefold_index(text: str) -> tuple[str, list[int]]:
    """Casefolded text plus a folded-offset → original-offset map."""
    folded_parts: list[str] = []
    original_positions: list[int] = []
    for idx, ch in enumerate(text or ""):
        folded = ch.casefold()
        folded_parts.append(folded)
        original_positions.extend([idx] * len(folded))
    return "".join(folded_parts), original_positions


@dataclass
class WikiPage:
    """One markdown file plus parsed metadata. `body` excludes YAML frontmatter."""
    path: Path       # full path on disk, e.g. wiki/people/jordan-friend.md
    stem: str        # filename without .md — used as the page ID in tools
    folder: str      # parent folder name, e.g. "people" (or "root" for wiki/*.md top level)
    title: str
    aliases: list
    tags: list
    content: str
    body: str          # content without frontmatter
    size: int
    frontmatter: dict
    wikilinks: list = field(default_factory=list)   # raw link targets extracted from [[...]]
    mtime: float = 0.0  # file mtime when indexed, for external-change detection
    body_lower: str = ""
    title_lower: str = ""


class WikiEngine:
    """In-memory wiki index built at startup from all wiki/**/*.md files.

    Indexes are updated incrementally after writes so the same process
    sees changes immediately without a full reload.
    """

    def __init__(self, wiki_dir: Path):
        self.wiki_dir = wiki_dir
        self.pages: dict[str, WikiPage] = {}                   # unique page key (folder/stem) -> page
        self.name_map: dict[str, str] = {}                     # lowercase name/alias -> unique page key
        self.word_index: dict[str, set] = defaultdict(set)     # inverted index: word -> unique page keys
        self._forms_by_len: dict[int, list] | None = None          # lazy length-bucketed form cache for fuzzy scan
        self.stem_words: dict[str, set] = {}                   # per-page title/tag tokens (search boost)
        self.backlinks: dict[str, set] = defaultdict(set)      # target page key -> keys of pages linking to it
        self.anchor_words: dict[str, set] = defaultdict(set)   # target page key -> word tokens of inbound display anchors
        self._load()

    @staticmethod
    def key_for(folder: str, stem: str) -> str:
        """Unique internal key for a page; bare stems remain valid only when unambiguous."""
        return stem if folder == "root" else f"{folder}/{stem}"

    def stem_keys(self, stem: str) -> list[str]:
        """Internal keys whose filename stem matches exactly."""
        return [key for key, page in self.pages.items() if page.stem == stem]

    # --- Loading & Indexing ---

    @staticmethod
    def _parse_frontmatter(text: str) -> tuple[dict, str]:
        """Parse standard YAML frontmatter without indexing metadata as body text."""
        if not text.startswith("---"):
            return {}, text
        match = re.match(r"\A---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text)
        if not match:
            return {}, text
        try:
            loaded = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            loaded = None
        fm = loaded if isinstance(loaded, dict) else {}
        fm = {str(k): v for k, v in fm.items()}
        return fm, text[match.end():].strip()

    def _load(self):
        """Walk the wiki tree once and build pages + search indexes."""
        if not self.wiki_dir.exists():
            raise FileNotFoundError(f"Wiki directory not found: {self.wiki_dir}")

        wiki_root = self.wiki_dir.resolve()
        for f in self.wiki_dir.rglob("*.md"):
            self._index_file(f, wiki_root)
        import time as _time
        self._last_scan = _time.time()
        self._rebuild_backlinks()

    def _rebuild_backlinks(self) -> None:
        """Invert every page's outgoing wikilinks into target -> sources.

        Resolution mirrors read-time lookup (name_map, case-insensitive).
        Unresolvable links are simply absent here — broken-link reporting is
        wiki_health's job, not the backlink index's. Full rebuild is cheap at
        personal-wiki scale and always correct, unlike incremental inversion
        which must track every edge through renames and content edits.
        """
        backlinks: dict[str, set] = defaultdict(set)
        for source_key, page in self.pages.items():
            for target in page.wikilinks:
                resolved = self._resolve_name(target)
                if resolved and resolved != source_key:
                    backlinks[resolved].add(source_key)
        self.backlinks = backlinks

        # Anchor-authority map: target stem -> word tokens of every display-text
        # anchor pointing at it across the vault. Rebuilt here because it inverts
        # the same edge set as backlinks and must stay consistent through renames.
        anchor_words: dict[str, set] = defaultdict(set)
        for source_key, page in self.pages.items():
            body = page.body if hasattr(page, "body") else ""
            for target, anchor in _extract_wikilink_anchors(body):
                resolved = self._resolve_name(target)
                if resolved and resolved != source_key:
                    anchor_words[resolved].update(_word_tokens(anchor))
        self.anchor_words = anchor_words

    def _resolve_name(self, name: str) -> str | None:
        """Resolve a wikilink target or page name to its unique internal key."""
        key = name.lower().strip()
        for variant in (key, key.replace(" ", "-"), key.replace("-", " ")):
            if variant in self.name_map:
                return self.name_map[variant]
        return None

    # Directories whose contents are never wiki pages. A vault living inside a
    # git repo or beside tooling would otherwise flood the index with noise
    # (.git internals, node_modules readmes) drowning real pages in search.
    _NOISE_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode"})

    def _index_file(self, f: Path, wiki_root: Path | None = None) -> None:
        """Index a single markdown file into pages + search indexes."""
        wiki_root = wiki_root or self.wiki_dir.resolve()
        try:
            if not f.resolve().is_relative_to(wiki_root):
                logging.getLogger("wiki-brain").warning("Skipping symlinked wiki file outside root: %s", f)
                return
        except OSError:
            return
        if any(part in self._NOISE_DIRS for part in f.parts):
            return
        rel = f.relative_to(self.wiki_dir)
        folder = str(rel.parent).replace("\\", "/")
        if folder == ".":
            folder = "root"

        try:
            # Strict decode first: errors="replace" silently corrupts invalid
            # bytes into U+FFFD, and a Latin-1/UTF-16 export pasted into the
            # vault would index garbage with zero warning — invisible data
            # corruption in the search surface. Decode strictly so the
            # corruption is visible, then fall back with a loud warning.
            try:
                text = f.read_text(encoding="utf-8")
            except UnicodeDecodeError as decode_error:
                logging.getLogger("wiki-brain").warning(
                    "Invalid UTF-8 in wiki file %s (%s) — indexing with replacement characters; convert the file to UTF-8",
                    f, decode_error,
                )
                text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            # One unreadable file must never take the whole brain down — sync
            # tools routinely garble permission bits, and a single 000-mode
            # file otherwise means total startup failure with zero pages served.
            logging.getLogger("wiki-brain").warning("Skipping unreadable wiki file %s: %s", f, exc)
            return
        fm, body = self._parse_frontmatter(text)

        title = fm.get("title", f.stem.replace("-", " ").title())
        title = str(title)
        aliases = fm.get("aliases", [])
        if isinstance(aliases, str):
            aliases = [aliases]
        elif not isinstance(aliases, list):
            aliases = [aliases] if aliases not in (None, "") else []
        aliases = [str(a) for a in aliases if a not in (None, "")]
        tags = fm.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        elif not isinstance(tags, list):
            tags = [tags] if tags not in (None, "") else []
        tags = [str(t) for t in tags if t not in (None, "")]

        wikilinks = _extract_wikilinks(body)

        try:
            file_mtime = f.stat().st_mtime
        except OSError:
            file_mtime = 0.0
        page = WikiPage(
            path=f, stem=f.stem, folder=folder,
            title=title, aliases=aliases, tags=tags,
            content=text, body=body, size=len(text),
            frontmatter=fm,
            wikilinks=wikilinks,
            mtime=file_mtime,
            body_lower=body.casefold(),
            title_lower=title.casefold(),
        )
        page_key = self.key_for(folder, f.stem)
        self.pages[page_key] = page

        # Build name lookup (stem, title, aliases — all lowercase)
        for name in [f.stem, title] + aliases:
            key = name.lower().strip()
            if key:
                self.name_map[key] = page_key
                # Also map hyphenated/spaced variants
                self.name_map[key.replace(" ", "-")] = page_key
                self.name_map[key.replace("-", " ")] = page_key

        # Build word-level inverted index
        words = set(_word_tokens(body))
        title_words = set(_word_tokens(title))
        stem_name_words = set(_word_tokens(f.stem.replace("-", " ")))
        tag_words = set()
        for t in tags:
            tag_words.update(_word_tokens(t))

        important_words = title_words | stem_name_words | tag_words
        self.stem_words[page_key] = important_words

        for w in words | important_words:
            self.word_index[w].add(page_key)
        self._forms_by_len = None

    def _prefix_index_matches(self, prefix: str, cap: int = 40) -> set:
        """Indexed words starting with `prefix`, found by bisecting the sorted
        key list — O(log n) per query word instead of scanning the whole index.
        Capped so common prefixes ('re', 'un') can't explode scoring cost."""
        import bisect
        keys = sorted(self.word_index.keys())
        lo = bisect.bisect_left(keys, prefix)
        out = set()
        for k in keys[lo:]:
            if not k.startswith(prefix):
                break
            out.add(k)
            if len(out) >= cap:
                break
        return out

    @staticmethod
    def _edit_distance_within(a: str, b: str, limit: int) -> bool:
        """True if Levenshtein(a, b) <= limit, with early termination. Banded
        DP — rows beyond `limit` from the diagonal can't reach the threshold."""
        if abs(len(a) - len(b)) > limit:
            return False
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i] + [0] * len(b)
            row_min = i
            for j, cb in enumerate(b, 1):
                cur[j] = min(
                    prev[j] + 1,
                    cur[j - 1] + 1,
                    prev[j - 1] + (ca != cb),
                )
                row_min = min(row_min, cur[j])
            if row_min > limit:
                return False
            prev = cur
        return prev[len(b)] <= limit

    def _fuzzy_index_matches(self, word: str, cap: int = 8) -> set:
        """Indexed words within edit distance 1 of `word` (2 for words of 7+
        letters — longer words tolerate more typo noise). Only consulted when a
        query token matches NOTHING exact or prefix — a total miss is either a
        typo or a word the wiki doesn't contain, and this recovers the typo
        case. Capped tight: corrections are guesses, not evidence."""
        if len(word) < 4:
            return set()
        # Numeric identifiers are never fuzzy-corrected: a one-digit difference
        # is a different entity (year, phone fragment, id), not a typo, so the
        # correction would inject false evidence. Ported from the private fork's
        # measured retrieval review.
        if word.isdigit():
            return set()
        limit = 1 if len(word) < 7 else 2
        # Length-bucketed scan: edit distance > limit is impossible when the
        # length gap exceeds limit, so only buckets within ±limit can match.
        # Scanning every indexed form cost ~30ms per miss-query at 4k forms
        # (measured 2026-12-19) and scales linearly with vault size; buckets
        # cut it by the length-spread factor. Cache invalidated on any index
        # mutation; rebuilt once per mutation batch, not per query.
        if self._forms_by_len is None:
            buckets: dict[int, list] = defaultdict(list)
            for k in self.word_index.keys():
                buckets[len(k)].append(k)
            self._forms_by_len = buckets
        out = set()
        wl = len(word)
        # Character-set prefilter: every insertion/substitution can introduce
        # at most one distinct character not present in the original word, so
        # len(set(candidate) - set(word)) > limit proves the candidate is out
        # of range — a necessary condition, never a false negative. Set
        # operations run at C speed, so the Python-level banded DP below only
        # executes on the handful of survivors. Measured at 1k pages / 8k
        # distinct forms (2026-12-19): 55-63ms -> ~10ms per miss-query.
        word_chars = set(word)
        for length in range(wl - limit, wl + limit + 1):
            for k in self._forms_by_len.get(length, ()):
                if len(out) >= cap:
                    return out
                if len(set(k) - word_chars) > limit:
                    continue
                if self._edit_distance_within(word, k, limit):
                    out.add(k)
        return out

    def _deindex_key(self, page_key: str) -> None:
        """Remove one page from all indexes (used before re-indexing or pruning)."""
        self.pages.pop(page_key, None)
        self.stem_words.pop(page_key, None)
        keys_to_del = [k for k, v in self.name_map.items() if v == page_key]
        for k in keys_to_del:
            self.name_map.pop(k, None)
        for word, stems in list(self.word_index.items()):
            if page_key in stems:
                stems.discard(page_key)
                if not stems:
                    self.word_index.pop(word, None)
        self._forms_by_len = None

    def _refresh_external_changes(self) -> None:
        """Pick up new/modified wiki files edited outside this process.

        Scans the tree at most once every 2 seconds; changed or new files are
        re-indexed in place. Deletions are handled by _prune_deleted_pages.
        """
        import time as _time
        now = _time.time()
        if now - getattr(self, "_last_scan", 0) < 2:
            return
        self._last_scan = now
        try:
            wiki_root = self.wiki_dir.resolve()
            for f in self.wiki_dir.rglob("*.md"):
                try:
                    rel = f.relative_to(self.wiki_dir)
                    folder = str(rel.parent).replace("\\", "/")
                    if folder == ".":
                        folder = "root"
                    page_key = self.key_for(folder, f.stem)
                    existing = self.pages.get(page_key)
                    mtime = f.stat().st_mtime
                    if existing is None or abs(existing.mtime - mtime) > 1e-6:
                        if existing is not None:
                            self._deindex_key(page_key)
                        self._index_file(f, wiki_root)
                except (OSError, ValueError):
                    continue
        except OSError:
            pass
        self._rebuild_backlinks()

    def _prune_deleted_pages(self) -> None:
        """Drop pages whose files were removed on disk (e.g. external git pull).

        Throttled to the same 2s cadence as the external-change scan: existence
        is a stat() per page, so unthrottled pruning made EVERY page resolution
        cost O(wiki size) syscalls — 1.3ms per lookup at 500 pages, scaling
        linearly downward. A deleted page lingering an extra 2s is the same
        tolerance external edits already have.
        """
        import time as _time
        now = _time.time()
        if now - getattr(self, "_last_prune", 0) < 2:
            return
        self._last_prune = now
        to_prune = [p for p in self.pages.values() if not p.path.exists()]
        if to_prune:
            for p in to_prune:
                log.info("Pruning deleted page from index: %s (path: %s)", p.stem, p.path)
                self._deindex_key(self.key_for(p.folder, p.stem))
            self._rebuild_backlinks()

    # --- Search ---

    def search(self, query: str, folder: str = "", limit: int = 10, tag: str = "") -> list[dict]:
        self._prune_deleted_pages()
        self._refresh_external_changes()
        query_lower = query[:2048].casefold().strip()
        query_words = set(_word_tokens(query_lower))
        if len(query_words) > 64:
            return []
        # English function words carry no retrieval evidence. The statistical
        # high-df filter below can't catch them in small vaults (a word in 5 of
        # 14 pages is under threshold), so the classic Lucene stopword set
        # handles the invariant core. Latin-script only by construction —
        # Tamil/abugida tokens are never in this list.
        _EN_STOP = {
            'a', 'an', 'and', 'are', 'as', 'at', 'be', 'but', 'by', 'for',
            'if', 'in', 'into', 'is', 'it', 'no', 'not', 'of', 'on', 'or',
            'such', 'that', 'the', 'their', 'then', 'there', 'these', 'they',
            'this', 'to', 'was', 'will', 'with', 'what', 'when', 'where',
            'who', 'whom', 'how', 'why', 'which', 'does', 'do', 'did', 'has',
            'have', 'had', 'i', 'you', 'he', 'she', 'we', 'me', 'him', 'her',
            'us', 'them', 'my', 'your', 'his', 'its', 'our', 'can', 'could',
            'would', 'should', 'than', 'so', 'too', 'very', 'just', 'about',
        }
        original_query_words = list(query_words)
        evidence_words = [w for w in query_words if w not in _EN_STOP]
        # Question words are stripped from EVIDENCE but the question-type
        # awareness below still sees the originals. If nothing but function
        # words remains there is literally no evidence to retrieve with —
        # returning noise here is worse than returning nothing.
        if not evidence_words:
            return []
        query_words = evidence_words

        if not query_words:
            return []

        scores: dict[str, float] = defaultdict(float)

        # Scoring tiers: body match (+2) · title/tag boost (+4) · phrase in title (+8) · phrase in body (+3)
        # Query words expand to indexed words by exact match OR prefix — without
        # this, searching "run" missed pages about "running" entirely (zero
        # stemming meant natural-language queries failed on every inflection).
        # Exact matches score full; prefix expansions score slightly less since
        # "run" also catches "rundown". Words under 3 chars stay exact-only.
        # IDF weighting (the reference-standard relevance signal): a word's
        # contribution scales with how RARE it is across the wiki. Without this,
        # common words contributed exactly as much as distinctive ones, so a
        # query like "the kubernetes deployment" ranked pages about "the"
        # equally with pages about kubernetes.
        total_docs = max(len(self.pages), 1)
        for word in query_words:
            indexed_forms = {word}
            if len(word) >= 3:
                indexed_forms |= self._prefix_index_matches(word)
            # Typo tolerance: only when the token is a total miss — no exact
            # form, no prefix expansion. Without this, "prefrences" or "jordn"
            # returned literally zero results even though the vault holds the
            # answer. Never consulted for correctly-spelled tokens, so it
            # cannot dilute exact-match rankings.
            fuzzy_forms: set[str] = set()
            if not any(self.word_index.get(f) for f in indexed_forms):
                fuzzy_forms = self._fuzzy_index_matches(word)
                indexed_forms |= fuzzy_forms
            df: set = set()
            for form in indexed_forms:
                df |= self.word_index.get(form, set())
            idf = math.log(1 + total_docs / max(len(df), 1))
            # Functional-stopword filter: a token indexed in most of the vault
            # discriminates nothing regardless of its dictionary meaning —
            # 'what is the' probes returned confident-looking noise because even
            # weak per-word evidence accumulates across enough pages. Beyond the
            # 60% df threshold the token contributes nothing at all; phrase,
            # title and alias boosts below still apply, so a page genuinely
            # ABOUT the phrase survives. Verified 2026-12-19: stopword-only
            # queries return nothing, mixed queries lose only the noise.
            # …but only with statistical significance: in tiny vaults (a new
            # adopter's first pages, or fixture-scale test vaults) a 60%-df
            # token is still real evidence — the owner wrote those few pages
            # deliberately. Four fixture regressions proved it 2026-12-19.
            if len(df) >= 10 and len(df) / total_docs > 0.6:
                continue
            # Per-word scoring takes the BEST single form per page, never the sum:
            # big aggregate pages carry many inflected forms and would otherwise
            # outscore the exact-match page by volume — exact (2.0) must always
            # outrank expansion-only (max 1.5) for the same word.
            best_per_page: dict[str, float] = defaultdict(float)
            for form in indexed_forms:
                exact = form == word
                tier = 2.0 if exact else (1.0 if form in fuzzy_forms else 1.5)
                for stem in self.word_index.get(form, set()):
                    val = tier * idf
                    if val > best_per_page[stem]:
                        best_per_page[stem] = val
            for stem, val in best_per_page.items():
                scores[stem] += val
                if val >= 2.0 * idf and stem in self.stem_words and word in self.stem_words[stem]:
                    scores[stem] += 4.0

        # Boost: exact phrase match in title
        for stem, page in self.pages.items():
            if stem not in scores:
                continue
            if query_lower in page.title_lower:
                scores[stem] += 8.0

        # Boost: query words matching curated aliases. Aliases are hand-authored
        # synonyms ("college" for the academics overview) — the strongest
        # vocabulary signal in the wiki, and the fix for queries whose natural
        # phrasing never appears verbatim in the target page's body.
        for stem, page in self.pages.items():
            if not page or not page.aliases:
                continue
            alias_words: set[str] = set()
            for alias in page.aliases:
                if isinstance(alias, str):
                    alias_words.update(_word_tokens(alias))
            if not alias_words:
                continue
            # length floor: 2-letter words ("my") match aliases as pure noise
            hits = sum(1 for w in query_words if len(w) >= 3 and w in alias_words)
            if hits:
                scores[stem] += 6.0 * hits

        # Boost: query words matching inbound anchor text. When authors write
        # [[profile|Alex Dev]] they are naming the target — the wiki's own link
        # graph declaring what a page is called. Without this, a canonical
        # entity page loses its own name to pages that merely mention the entity
        # often (observed live: "who is alex" ranked a tooling notes page above
        # the profile because enriched pages mentioned Alex more times).
        # Weighted below curated aliases (6.0) since anchors are written for
        # readability, not curation — but far above raw body frequency.
        for stem, words in self.anchor_words.items():
            if stem not in scores or not words:
                continue
            hits = sum(1 for w in query_words if len(w) >= 3 and w in words)
            if hits:
                scores[stem] += 4.0 * hits

        # Boost: question-type awareness. A "who" question asks about a person —
        # standard entity-type-aware retrieval; the wiki's folder structure
        # already encodes entity types, so person pages (the people/ folder,
        # plus the owner profile page) get a modest boost. Without it, "who
        # designed the schema" ranked the database notes above the person who
        # designed it, because the object of the question out-frequencies the
        # subject across the corpus. Kept modest (3.0): it tips ties toward the
        # person, it does not overpower direct evidence.
        if "who" in original_query_words:
            for stem in list(scores.keys()):
                page = self.pages.get(stem)
                if page and (page.folder.lower() == "people" or stem == "profile"):
                    scores[stem] += 3.0

        # Boost: exact phrase match in body (only for candidates), normalized by
        # document length — a phrase hit in a 2 KB curated page is far more
        # significant than the same hit in a 200 KB transcript archive, because
        # conversational archives quote the user's own phrasing verbatim by volume.
        # Without normalization, factual personal queries ("my phone number")
        # ranked transcripts above the curated page that actually holds the fact.
        # Reference pages (~2 KB) get the full boost; 200 KB archives get ~0.3x.
        # Measured strictly-positive on the real-vault eval harness.
        for stem in list(scores.keys()):
            page = self.pages.get(stem)
            if page and query_lower in page.body_lower:
                size_kb = max(len(page.body) / 1024, 0.5)
                scores[stem] += 3.0 / math.sqrt(size_kb / 2.0)

        # Filter by folder
        if folder:
            folder_lower = folder.lower().strip()
            scores = {
                s: sc for s, sc in scores.items()
                if s in self.pages and self.pages[s].folder.lower() == folder_lower
            }

        # Filter by tag — tags are the wiki's structured cross-cutting metadata:
        # a folder can only partition, but "person" or "hackathon" span folders.
        # Without this, combining a content query with a tag constraint required
        # client-side intersection of full result sets.
        if tag:
            tag_lower = tag.lower().strip()
            scores = {
                s: sc for s, sc in scores.items()
                if s in self.pages and tag_lower in [str(t).strip().lower() for t in self.pages[s].tags]
            }

        # Tiebreak: exact score ties are common (every boost saturates
        # identically across similar pages) — insertion-order tiebreak is
        # arbitrary. Recency is the principled tiebreak: equally relevant,
        # recently-maintained knowledge wins. Strictly bounded: only reorders
        # pages whose scores are exactly equal. Stable-sort chaining: sort by
        # recency first, then by score — ties keep the recency order.
        def _recency_key(item):
            page = self.pages.get(item[0])
            if page is not None and isinstance(page.frontmatter, dict):
                # updated beats created beats extracted (archives carry only the
                # extraction date) — ISO dates and datetime objects both str()
                # into correctly-sorting ISO form.
                for field in ("updated", "created", "extracted"):
                    val = page.frontmatter.get(field)
                    if val:
                        return str(val)
            return ""

        # Deterministic tiebreak chain: score, then recency, then page key.
        # Without the page-key floor, equal-scored/equal-recency pages fall back
        # to insertion order — which is SET iteration order, hash-randomized per
        # process: identical queries reshuffled across server restarts (observed
        # live: the same fuzzy query ordered five tied pages three different
        # ways in three processes). Python sorts are stable, so ordering the
        # input by page key first makes the chain fully deterministic.
        by_key = sorted(scores.items(), key=lambda x: x[0])
        # Quantize the sort key: mathematically-equal scores accumulate in
        # hash-randomized set-iteration order, so float noise (~1e-16) can
        # untie them differently per process — defeating the deterministic
        # chain below. Rounding to 9 decimals makes noise-level differences
        # exact ties again, resolved by recency then key. Real score gaps in
        # this engine are always >= 0.01, far above the quantum.
        by_recency = sorted(by_key, key=_recency_key, reverse=True)
        ranked = sorted(by_recency, key=lambda x: -round(x[1], 9))[:limit]

        results = []
        for stem, score in ranked:
            page = self.pages[stem]
            pos = self._match_pos(page.body, query_lower, folded_text=page.body_lower)
            excerpt = self._excerpt(page.body, query_lower, match_pos=pos)
            results.append({
                "page": stem,
                "title": page.title,
                "folder": page.folder,
                "score": round(score, 1),
                "excerpt": excerpt,
                "line": page.body[:pos].count("\n") if pos >= 0 else 0,
                "tags": page.tags[:6],
                "size_kb": round(page.size / 1024, 1),
            })
        return results



    def _match_pos(self, text: str, query: str, folded_text: str | None = None) -> int:
        """Original-text char offset of the best casefolded match, or -1.

        Unicode casefolding can change string length (for example ß → ss), so
        positions found in folded text are mapped back before excerpting or
        counting lines. Sharing this helper keeps excerpts and line numbers in
        agreement.
        """
        if folded_text is None:
            folded_text = text.casefold()
        needle = (query or "").casefold()
        folded_pos = folded_text.find(needle) if needle else -1
        if folded_pos == -1:
            words = [w for w in _word_tokens(query) if len(w) >= 2]
            def rarity(w: str) -> int:
                return len(self.word_index.get(w, ()))
            present = [w for w in words if w in folded_text]
            for word in sorted(present, key=rarity):
                folded_pos = folded_text.find(word)
                if folded_pos != -1:
                    break
        if folded_pos == -1:
            return -1
        if len(folded_text) == len(text):
            return min(folded_pos, len(text))
        _folded, original_positions = _casefold_index(text)
        if folded_pos >= len(original_positions):
            return len(text)
        return original_positions[folded_pos]

    def _excerpt(
        self,
        text: str,
        query: str,
        length: int = SEARCH_EXCERPT_LEN,
        folded_text: str | None = None,
        match_pos: int | None = None,
    ) -> str:
        pos = self._match_pos(text, query, folded_text=folded_text) if match_pos is None else match_pos
        if pos == -1:
            return text[:length].strip() + ("..." if len(text) > length else "")

        start = max(0, pos - length // 3)
        end = min(len(text), pos + length)
        excerpt = text[start:end].strip()
        if start > 0:
            excerpt = "…" + excerpt
        if end < len(text):
            excerpt += "…"
        # Clean up markdown noise
        excerpt = re.sub(r"\n{2,}", "\n", excerpt)
        return excerpt

    # --- Page Retrieval ---

    def get_page(self, name: str) -> WikiPage | None:
        """Resolve a page by stem, title, alias, or fuzzy match (7-step ladder)."""
        self._prune_deleted_pages()
        self._refresh_external_changes()
        name_lower = name[:500].lower().strip().strip("/").removesuffix(".md")
        if not name_lower:
            return None

        # 1. Exact unique page key (folder/stem or root stem)
        if name_lower in self.pages:
            return self.pages[name_lower]

        # 2. Bare filename stem. It resolves only when exactly one page uses it;
        # duplicate stems across folders must be addressed as folder/stem.
        stem_matches = self.stem_keys(name_lower)
        if len(stem_matches) == 1:
            return self.pages[stem_matches[0]]
        if len(stem_matches) > 1:
            return None

        # 3. Name map (title, alias, variant)
        stem = self.name_map.get(name_lower)
        if stem and stem in self.pages:
            return self.pages[stem]

        # 4. Hyphen / space / underscore variants
        for variant in [
            name_lower.replace(" ", "-"),
            name_lower.replace("-", " "),
            name_lower.replace("_", "-"),
            name_lower.replace(" ", ""),
        ]:
            stem = self.name_map.get(variant)
            if stem and stem in self.pages:
                return self.pages[stem]

        # 5. Slash inputs are explicit paths — confine to the stated folder.
        # The old fallback recursed on the bare stem, so "work/diary" silently
        # returned personal/diary when only that existed: cross-folder content
        # served under a false provenance. Only noise prefixes (wiki/) strip.
        if "/" in name_lower:
            stripped = name_lower
            for noise in ("wiki/",):
                if stripped.startswith(noise):
                    stripped = stripped[len(noise):]
                    break
            if stripped != name_lower and stripped in self.pages:
                return self.pages[stripped]
            return None

        # 6. Substring match on stems (e.g. "diary" matches "diary-2026-04-17")
        matches = [key for key, page in self.pages.items() if name_lower in page.stem]
        if len(matches) == 1:
            return self.pages[matches[0]]

        # 7. Substring match on titles
        title_matches = [
            p for p in self.pages.values()
            if name_lower in p.title.lower()
        ]
        if len(title_matches) == 1:
            return title_matches[0]

        # 8. Best fuzzy: stem contains all query words
        query_words = set(name_lower.replace("-", " ").split())
        if query_words:
            candidates = []
            for stem_key, page in self.pages.items():
                combined = (page.stem + " " + page.title).lower()
                if all(w in combined for w in query_words):
                    candidates.append(page)
            if len(candidates) == 1:
                return candidates[0]
            # If multiple matches, prefer shorter stems (more specific)
            if candidates:
                candidates.sort(key=lambda p: len(p.stem))
                return candidates[0]

        return None

    def list_pages(self, folder: str = "") -> list[dict]:
        self._prune_deleted_pages()
        self._refresh_external_changes()
        pages = []
        for key, page in sorted(self.pages.items(), key=lambda item: (item[1].folder, item[1].stem)):
            if folder and page.folder.lower() != folder.lower().strip():
                continue
            pages.append({
                "page": key,
                "stem": page.stem,
                "title": page.title,
                "folder": page.folder,
                "tags": page.tags[:4],
                "size_kb": round(page.size / 1024, 1),
            })
        return pages

    def get_folders(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for page in self.pages.values():
            counts[page.folder] += 1
        return dict(sorted(counts.items()))


# ---------------------------------------------------------------------------
# Helper: truncate for LLM context
# ---------------------------------------------------------------------------

def _truncate(text: str, max_chars: int = MAX_RESPONSE_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n\n---\n*[Truncated — showing {max_chars:,} of {len(text):,} chars. Use search for specific sections.]*"


# ---------------------------------------------------------------------------
# Auth middleware
# LEARN: Only used when deployed on the web (Render). Cursor local mode skips this.
#        MCP_API_KEY is like a password clients must send to use your cloud server.
# ---------------------------------------------------------------------------

log = logging.getLogger("wiki-brain")

# Unauthenticated paths when MCP_API_KEY is set (/health handled separately below).
_OPEN_PATHS = {"/"}

_TRUTHY = ("1", "true", "yes")
_TOKEN_QS_RE = re.compile(r"(?i)((?:^|[?&\s])token=)[^&\s\"']*")


def _redact_query_token(text: str) -> str:
    """Mask any ``token=...`` value in a URL / query string / log line."""
    return _TOKEN_QS_RE.sub(r"\1[REDACTED]", text)


class _RedactQueryTokenFilter(logging.Filter):
    """Strip ``token=`` values from log records (e.g. uvicorn access logs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "token=" in record.msg.lower():
            record.msg = _redact_query_token(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                _redact_query_token(a) if isinstance(a, str) and "token=" in a.lower() else a
                for a in record.args
            )
        return True


def _install_log_redaction() -> None:
    f = _RedactQueryTokenFilter()
    for name in ("", "uvicorn", "uvicorn.access", "uvicorn.error", "httpx", "wiki-brain"):
        lg = logging.getLogger(name)
        if not any(isinstance(x, _RedactQueryTokenFilter) for x in lg.filters):
            lg.addFilter(f)
        for h in lg.handlers:
            if not any(isinstance(x, _RedactQueryTokenFilter) for x in h.filters):
                h.addFilter(f)


class APIKeyMiddleware(BaseHTTPMiddleware):
    """HTTP auth for cloud deploys only — stdio transport never reaches this.

    Token via ``Authorization: Bearer …``. The legacy ``?token=`` query param is
    rejected unless explicitly opted into (``allow_query_token`` /
    MCP_ALLOW_QUERY_TOKEN=1) because URLs leak into logs, history and referers.
    When allowed, the token is stripped from the query string before the
    request reaches the app or the access log.
    Compares SHA-256 digests so timing does not leak key length.
    Only installed when MCP_API_KEY is set; HTTP startup refuses to run without
    it unless MCP_ALLOW_UNAUTHENTICATED=1 (which binds to 127.0.0.1).
    """

    def __init__(self, app, api_key: str | None, allow_query_token: bool = False):
        super().__init__(app)
        self._key = api_key.encode() if api_key else None
        self._allow_query_token = allow_query_token

    @staticmethod
    def _strip_query_token(request: Request) -> None:
        qs: bytes = request.scope.get("query_string", b"") or b""
        if b"token" not in qs.lower():
            return
        kept = [
            part for part in qs.split(b"&")
            if part and part.split(b"=", 1)[0].lower() != b"token"
        ]
        request.scope["query_string"] = b"&".join(kept)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Public health / root endpoints — no auth, short-circuit
        if path in ("/health", "/healthz"):
            # Include the deploy stamp — without it a stale production is
            # indistinguishable from a current one (the same blindness that hid
            # the store backend's weeks-old deploy for days).
            return JSONResponse({
                "status": "ok",
                "service": "wiki-brain",
                "transport": os.environ.get("MCP_TRANSPORT", "streamable-http"),
                "commit": os.environ.get("RENDER_GIT_COMMIT") or "unknown",
                # "demo" means the deployment serves fictional content — the
                # silent-misconfiguration state that made production useless
                # undetectably. Count is metadata only, never names/content.
                "wiki_source": _WIKI_SOURCE,
                "wiki_pages": len(_get_engine().pages),
                # Whether write credentials are CONFIGURED (never the values) —
                # with default-on hydration, demo + creds-configured means
                # hydration itself failed; demo + no-creds means the service
                # simply can't reach the vault. One curl now distinguishes.
                "write_configured": bool(
                    os.environ.get("GITHUB_TOKEN", "").strip()
                    and os.environ.get("GITHUB_REPO", "").strip()
                ),
                # Why hydration failed when it did — the difference between
                # "demo because no creds" (fix: env) and "demo despite creds"
                # (fix: whatever this says). Null when hydration succeeded or
                # was never applicable.
                "hydrate_error": _HYDRATE_ERROR,
            })

        q_token = request.query_params.get("token", "")
        if q_token:
            self._strip_query_token(request)

        if self._key is None:
            return JSONResponse({"error": "Server auth not configured"}, status_code=503)
        elif path in _OPEN_PATHS:
            response = await call_next(request)
        else:
            token_bytes: bytes | None = None
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                token_bytes = auth[len("Bearer "):].encode()
            elif q_token:
                if not self._allow_query_token:
                    log.warning(
                        "[AUTH] Rejected query-string token auth from %s — use Authorization: Bearer "
                        "(rotate MCP_API_KEY if this URL was shared or logged)",
                        request.client.host if request.client else "?",
                    )
                    return JSONResponse(
                        {"error": "Unauthorized: send the API key in an Authorization: Bearer header"},
                        status_code=401,
                        headers={"Referrer-Policy": "no-referrer"},
                    )
                token_bytes = q_token.encode()

            if token_bytes is None:
                log.warning("[AUTH] No token from %s %s", request.client.host if request.client else "?", path)
                return JSONResponse({"error": "Unauthorized"}, status_code=401)

            if not hmac.compare_digest(
                hashlib.sha256(token_bytes).digest(),
                hashlib.sha256(self._key).digest(),
            ):
                log.warning("[AUTH] Invalid token from %s", request.client.host if request.client else "?")
                return JSONResponse({"error": "Forbidden"}, status_code=403)

            response = await call_next(request)

        if q_token:
            response.headers["Referrer-Policy"] = "no-referrer"
        return response


class BodyLimitMiddleware:
    """Reject oversize MCP POST bodies — pure ASGI, no BaseHTTPMiddleware.

    BaseHTTPMiddleware cannot replay a consumed request body downstream in
    starlette >= 1.x: reading request.stream() in dispatch() marks the stream
    consumed and the downstream app receives an EMPTY body no matter what
    receive channel the replacement Request carries (verified empirically —
    every JSON-RPC POST to /mcp failed with 'parse error at char 0'). Pure
    ASGI middleware owns the receive channel directly, so the buffered body
    replays exactly once and subsequent polls return empty terminal chunks
    rather than a spurious disconnect that downstream would read as an abort.
    """

    def __init__(self, app, max_bytes: int = 2 * 1024 * 1024):
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, send, status: int, message: str) -> None:
        import json as _json
        payload = _json.dumps({"error": message}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
        })
        await send({"type": "http.response.body", "body": payload})

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or self.max_bytes <= 0
            or scope.get("method") != "POST"
            or not scope.get("path", "").startswith(("/mcp", "/messages"))
        ):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        try:
            declared = int((headers.get(b"content-length") or b"0").decode() or "0")
        except ValueError:
            declared = 0
        if declared > self.max_bytes:
            await self._reject(send, 413, "Request body too large")
            return

        # Chunked or otherwise undeclared bodies must be bounded while they are
        # read, not trusted because no Content-Length header was supplied.
        body = bytearray()
        disconnected = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
                break
            if message["type"] != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > self.max_bytes:
                await self._reject(send, 413, "Request body too large")
                return
            if not message.get("more_body"):
                break

        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            # After the replayed body, delegate to the ORIGINAL channel: the
            # streamable-http response is a long-lived SSE stream whose response
            # task polls receive() for client disconnects. Spinning out empty
            # terminal chunks instead crashes the SSE task group — and a
            # fabricated disconnect would read as a client abort.
            return await receive()

        await self.app(scope, replay_receive, send)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Small fixed-window limiter for MCP POSTs, keyed by client IP.

    This is intentionally dependency-free and best-effort (per-process memory).
    It limits write/read tool invocation volume without affecting SSE streams,
    health checks, or the root endpoint. Set MCP_RATE_LIMIT_PER_MINUTE=0 to
    disable it.
    """

    def __init__(self, app, limit_per_minute: int = 120):
        super().__init__(app)
        self.limit = limit_per_minute
        self.window = 60.0
        self._hits: dict[str, tuple[int, float]] = {}

    async def dispatch(self, request: Request, call_next):
        if self.limit <= 0 or request.method != "POST" or not request.url.path.startswith(("/mcp", "/messages")):
            return await call_next(request)

        # Behind a proxy (Render, Cloudflare, nginx) request.client.host is the
        # PROXY's IP — every real client collapses into one shared bucket and the
        # limiter 429s everyone once tripped. The proxy chain appends client IPs
        # to X-Forwarded-For, so the last entry is the closest thing to the real
        # client. XFF is client-spoofable in theory, but this limiter guards an
        # API-key-gated service against accidents, not keyless attackers.
        client = request.client.host if request.client else "unknown"
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            client = xff.split(",")[-1].strip() or client
        now = time.monotonic()
        count, reset_at = self._hits.get(client, (0, now + self.window))
        if now >= reset_at:
            count, reset_at = 0, now + self.window
        count += 1
        self._hits[client] = (count, reset_at)

        if len(self._hits) > 10_000:
            self._hits = {ip: hit for ip, hit in self._hits.items() if hit[1] > now}

        if count > self.limit:
            retry = max(1, int(reset_at - now))
            return JSONResponse(
                {"error": "Rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(retry)},
            )
        return await call_next(request)


# ---------------------------------------------------------------------------
# MCP Server
# LEARN: FastMCP registers @mcp_server.tool() functions so AI clients can call them.
#        "instructions" is a system prompt hint telling the model which tools exist.
# ---------------------------------------------------------------------------

mcp_server = FastMCP(
    "wiki-brain",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", 8000)),
    instructions=(
        "You have access to the user's personal markdown wiki via Wiki Brain.\n\n"
        "READ the wiki using: search to find relevant pages, grep_wiki for exact/regex line-level matches (verbatim strings, IDs, error text), then fetch (by the "
        "id returned from search) to read a page's full markdown content. Other "
        "read tools: read_page (single page), read_pages (batch up to 10 pages in "
        "one call — use when you need several pages), get_backlinks (what links to "
        "a page), get_status, list_pages, list_folders, get_people, get_stats. "
        "Large pages: read_page(offset, limit) pages through big transcripts "
        "line-windowed; has_more tells you when to continue. "
        "NAVIGATE by structure: list_tags + pages_by_tag explore topic clusters, "
        "get_graph exports the wikilink graph, suggest_links finds unlinked "
        "mentions. ORIENT temporally: recent_changes shows what changed in the "
        "last days — call it at session start instead of re-reading everything. "
        "TIME-TRAVEL: page_history lists a page's git commits (when/why it "
        "changed), read_page_version reads the page at any commit, page_diff "
        "shows exactly what changed since a commit — use when the user asks "
        "what something said before or what changed. "
        "wiki_health_check reports structural problems.\n\n"
        "WRITE to the wiki when the user says things like 'add this', 'update', "
        "'remember this in my wiki', 'save this'. Use create_folder for a new "
        "empty directory (optional index page), create_page for new documents, "
        "update_page to replace content, append_to_page to add sections, "
        "delete_page / delete_folder to remove, rename_page / rename_folder / "
        "move_page to reorganize, replace_section to rewrite one headed section, edit_lines to swap an exact block in place (table rows, single sentences) "
        "in place, remove_lines to delete an exact block, ingest_url to fetch a web page or PDF into the wiki as a cited source page (use it when the user shares a link to save), write_pages to apply "
        "many create/update/delete operations in ONE atomic commit — prefer it "
        "for ingests and reorganizations that touch several pages. "
        "Prefer append_to_page, replace_section, or remove_lines, update_page_meta (tags/aliases) over update_page for small "
        "edits — full replacement risks losing content you haven't read. "
        "Writes commit to GitHub; changes are visible via search/read."
    ),
)

# Singleton — building the index scans every .md file; defer until first tool call.
_engine: WikiEngine | None = None
_mtime_snapshot: tuple[int, float] | None = None
_last_mtime_scan: float = 0.0


def _wiki_mtime_snapshot() -> tuple[int, float]:
    """(page count, latest mtime) across the wiki — the cheap change detector."""
    count = 0
    latest = 0.0
    for root, dirs, files in os.walk(WIKI_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
        for f in files:
            if f.endswith(".md"):
                count += 1
                try:
                    m = os.path.getmtime(os.path.join(root, f))
                    if m > latest:
                        latest = m
                except OSError:
                    pass
    return count, latest


def _get_engine() -> WikiEngine:
    global _engine, _mtime_snapshot, _last_mtime_scan
    if _engine is None:
        _engine = WikiEngine(WIKI_DIR)
    # mtime auto-reload: edits made outside the server (Obsidian, a text editor,
    # git pull) must reach the running server without a manual reload_wiki —
    # otherwise the in-memory index silently serves pre-edit content for the
    # whole session. Throttled to one filesystem scan per 3 seconds; a scan at
    # vault scale is single-digit milliseconds. Server-initiated writes update
    # memory and disk together, so a self-triggered reload is idempotent.
    now = time.monotonic()
    if now - _last_mtime_scan >= 3.0:
        _last_mtime_scan = now
        try:
            snap = _wiki_mtime_snapshot()
        except OSError:
            snap = None
        if snap is not None:
            if _mtime_snapshot is None:
                _mtime_snapshot = snap
            elif snap != _mtime_snapshot:
                _engine = WikiEngine(WIKI_DIR)
                _mtime_snapshot = snap
                logging.getLogger("wiki-brain").info("wiki auto-reloaded — external edits detected on disk")
    return _engine


# ---------------------------------------------------------------------------
# Read tools — query the in-memory index (responses pass through sanitize)
# LEARN: These run without GitHub. They only read files already on disk / in memory.
#        structured_output=True means the AI gets JSON fields, not just a string.
# ---------------------------------------------------------------------------

def _page_id(page: "WikiPage") -> str:
    """Stable identifier a client passes back to `fetch`. `folder/stem` keeps it
    unique across folders and is resolvable by `engine.get_page` (handles the slash)."""
    if page.folder and page.folder != "root":
        return f"{page.folder}/{page.stem}"
    return page.stem


_citation_branch_cache: str | None = None

def _citation_branch(repo: str) -> str:
    """Branch for citation links — resolved from the repo's actual default, never
    guessed: a hardcoded 'main' 404s every citation for master-default vaults."""
    global _citation_branch_cache
    if _citation_branch_cache is None:
        try:
            from writer import _resolve_default_branch  # type: ignore
            token = os.environ.get("GITHUB_TOKEN", "").strip()
            _citation_branch_cache = _resolve_default_branch(token, repo, "main")
        except Exception:
            _citation_branch_cache = "main"
    return _citation_branch_cache


def _quote_url_path(path: str) -> str:
    """Percent-encode every path segment while preserving `/` separators."""
    return "/".join(quote(segment, safe="") for segment in path.split("/"))


def _page_url(page: "WikiPage") -> str:
    """Canonical URL for ChatGPT citations. Points at the source markdown on GitHub
    when GITHUB_REPO is configured; otherwise a stable wiki:// reference."""
    rel = f"{page.stem}.md" if (not page.folder or page.folder == "root") else f"{page.folder}/{page.stem}.md"
    rel = _quote_url_path(rel)
    repo = os.environ.get("GITHUB_REPO", "").strip()
    # install.sh copies .env.example verbatim, so an untouched .env carries the
    # placeholder your-org/wiki-brain — citation URLs would point at a repo that
    # can never exist. Treat the placeholder as unconfigured: the wiki://
    # fallback is honest where a broken GitHub link is not.
    if repo.lower() == "your-org/wiki-brain":
        repo = ""
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        branch = os.environ.get("GITHUB_BRANCH", "").strip() or _citation_branch(repo)
        branch = quote(branch, safe="/")
        repo_path = _quote_url_path(repo)
        return f"https://github.com/{repo_path}/blob/{branch}/wiki/{rel}"
    return f"wiki://{rel}"


def _public_pages(engine: WikiEngine) -> list[WikiPage]:
    """Pages the model is allowed to know exist at the output boundary."""
    return [page for page in engine.pages.values() if not sanitize.is_private(page)]


def _public_folder_counts(engine: WikiEngine) -> dict[str, int]:
    """Folder counts over model-visible pages only; private-only folders disappear."""
    counts: dict[str, int] = defaultdict(int)
    for page in _public_pages(engine):
        counts[page.folder] += 1
    return dict(sorted(counts.items()))


def _public_page_rel_paths(engine: WikiEngine) -> set[str]:
    """Relative markdown paths for model-visible pages, used to filter file metadata."""
    paths: set[str] = set()
    for page in _public_pages(engine):
        rel = f"{page.stem}.md" if page.folder == "root" else f"{page.folder}/{page.stem}.md"
        paths.add(rel)
    return paths



def _out_text(value: Any) -> str:
    """Redacted display text; structural ids/paths remain intact for tool interoperability."""
    return sanitize.redact(str(value or ""))


def _out_text_list(values: Any) -> list[str]:
    """Redacted display metadata list."""
    return [_out_text(value) for value in (values or [])]



# OpenAI connector response contracts. TypedDict is intentional here: FastMCP
# turns these types into precise outputSchema JSON while the functions continue
# returning plain dicts for backward-compatible direct Python callers.
class SearchResultItemRequired(TypedDict):
    id: str
    title: str
    url: str


class SearchResultItem(SearchResultItemRequired):
    text: str


class SearchToolOutput(TypedDict):
    # Keep the OpenAI connector payload exact: no optional root error field that
    # FastMCP would serialize as null on successful searches.
    results: list[SearchResultItem]


class FetchToolOutputRequired(TypedDict):
    id: str
    title: str
    text: str
    url: str


class FetchToolOutput(FetchToolOutputRequired):
    metadata: dict[str, str]


class ReadPageToolOutputBase(TypedDict):
    found: bool
    query: str
    suggestions: list[str]
    summary: str


class ReadPageToolOutput(ReadPageToolOutputBase):
    page: str
    title: str
    folder: str
    body: str
    tags: list[str]
    aliases: list[str]
    size_kb: float
    total_lines: int
    offset: int
    lines_returned: int
    has_more: bool
    next_offset: int | None
    ambiguous: bool


def _read_page_missing(name: str, suggestions: list[str], summary: str, ambiguous: bool = False) -> ReadPageToolOutput:
    """Invariant missing-page response: no optional-key ambiguity for clients."""
    return {
        "found": False,
        "query": name,
        "suggestions": suggestions,
        "summary": summary,
        "page": "",
        "title": "",
        "folder": "",
        "body": "",
        "tags": [],
        "aliases": [],
        "size_kb": 0.0,
        "total_lines": 0,
        "offset": 0,
        "lines_returned": 0,
        "has_more": False,
        "next_offset": None,
        "ambiguous": ambiguous,
    }


# LEARN: ChatGPT (and deep research / company knowledge) require an MCP server to
#        expose two read tools that match OpenAI's schema exactly:
#          - search(query)  -> {"results": [{"id", "title", "url"}, ...]}
#          - fetch(id)      -> {"id", "title", "text", "url", "metadata"}
#        ChatGPT calls search first, then fetch(id) to pull a page's FULL markdown
#        so it can display and cite it. Without a conforming fetch tool the
#        connector finds pages but never shows their content.
@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def grep_wiki(pattern: str, folder: str = "", max_results: int = 30, ignore_case: bool = True, context_lines: int = 0) -> str:
    """Exact-substring or regex search across all page content — precision complement
    to ranked search: use it for verbatim strings, error messages, IDs, or syntax.

    Args:
        pattern:       text or regex to match (invalid regex falls back to literal text).
        folder:        restrict to one folder (default: all).
        max_results:   cap on returned matches (default 30).
        ignore_case:   case-insensitive matching (default true).
        context_lines: lines of surrounding context per match, like grep -C (0–5, default 0).

    Returns matching lines with page keys and line numbers — pair with read_page's
    offset/limit windows to jump straight to context. Privacy gates apply exactly
    as in search/read_page.
    """
    pattern = (pattern or "").strip()
    if not pattern:
        return "Error: pattern is required."
    if len(pattern) > 500:
        return "Error: pattern too long (max 500 characters)."
    max_results = max(1, min(int(max_results or 30), 100))
    context_lines = max(0, min(int(context_lines or 0), 5))
    engine = _get_engine()

    flags = re.IGNORECASE if ignore_case else 0
    try:
        # the regex module (not stock re): nested-quantifier patterns are
        # memoized instead of exponential, and search accepts a timeout —
        # stock re lets one catastrophic pattern hang the server process.
        rx = unicode_regex.compile(pattern, flags)
    except Exception:
        rx = unicode_regex.compile(unicode_regex.escape(pattern), flags)
    if rx.pattern in ("", ".*", "^", "$"):
        return "Error: pattern matches everything — be more specific."

    timeout_lines = [0]

    def _rx_search(line: str, _rx=rx):
        try:
            return _rx.search(line, timeout=0.5)
        except TimeoutError:
            timeout_lines[0] += 1
            return None

    blocks: list[str] = []
    match_count = 0
    pages_scanned = 0
    truncated = False
    for key in sorted(engine.pages):
        page = engine.pages[key]
        if folder and page.folder != folder.strip().strip("/"):
            continue
        if sanitize.is_private(page):
            continue
        pages_scanned += 1
        lines = page.body.split("\n")
        hits = [i for i, line in enumerate(lines) if _rx_search(line)]
        if not hits:
            continue
        budget = max_results - match_count
        take = hits[:budget]
        if len(hits) > len(take):
            truncated = True
        match_count += len(take)
        # expand windows around hits and merge overlaps (grep -C semantics)
        windows: list[list] = []
        for i in take:
            start = max(0, i - context_lines)
            end = min(len(lines) - 1, i + context_lines)
            if windows and start <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], end)
                windows[-1][2].add(i)
            else:
                windows.append([start, end, {i}])
        for start, end, hitset in windows:
            out = []
            for n in range(start, end + 1):
                text = lines[n].strip()
                if len(text) > 160:
                    text = text[:157] + "..."
                if n in hitset:
                    out.append(f"`{key}`:{n + 1}: {text}")
                else:
                    out.append(f"`{key}`-{n + 1}- {text}")
            blocks.append("\n".join(out))
        if match_count >= max_results:
            truncated = True  # budget exhausted — more matches may exist in unscanned pages
            break

    timeout_note = ""
    if timeout_lines[0]:
        timeout_note = f" (note: {timeout_lines[0]} line(s) skipped — pattern hit the 0.5s/line backtracking guard; simplify it for reliable results)"
    if not blocks:
        return f"No matches for `{pattern}` across {pages_scanned} pages.{timeout_note}"
    header = f"**{match_count}{'+' if truncated else ''} match(es)** for `{pattern}`"
    if folder:
        header += f" in `{folder}`"
    if timeout_lines[0]:
        header += f" — {timeout_lines[0]} line(s) skipped by the backtracking guard"
    joiner = "\n--\n" if context_lines else "\n"
    return header + "\n\n" + joiner.join(blocks)


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def search(query: str) -> SearchToolOutput:
    """Search the personal markdown wiki and return matching pages.

    Returns a list of results, each with an `id` (pass it to `fetch` to read the
    full page), a `title`, and a `url`. Use this first to find relevant pages,
    then call `fetch` with a result's `id` to read its complete markdown content.

    Args:
        query: Search terms (e.g., 'task tracker', 'python notes', 'mongodb').
    """
    if len(query) > 2048:
        raise ValueError("query too long (max 2048 characters)")
    engine = _get_engine()
    # Internal cap 25 (not the engine default 10): the connector contract fixes
    # the query-only signature, but nothing constrains how many results we
    # return — broad queries in a large vault truncate invisibly at 10.
    raw = engine.search(query, limit=25)

    results: list[dict[str, Any]] = []
    for r in raw:
        page = engine.pages.get(r["page"])
        if not page or sanitize.is_private(page):
            continue
        results.append({
            "id":    _page_id(page),
            "title": _out_text(page.title),
            "url":   _page_url(page),
            # `text` is an optional snippet ChatGPT may show under the result.
            "text":  sanitize.redact(r.get("excerpt", "")),
        })

    # OpenAI's schema expects the structured payload to be exactly {"results": [...]}.
    # FastMCP also emits this dict as JSON in the content array, satisfying the
    # "both structuredContent and JSON-encoded text" requirement for connectors.
    return {"results": results}


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def fetch(id: str) -> FetchToolOutput:
    """Fetch the full markdown content of a wiki page by its id.

    Call this with an `id` returned by `search` (e.g. 'personal/profile' or
    'profile'). Returns the page's complete markdown so it can be displayed and
    cited.

    Args:
        id: The page identifier from a `search` result (folder/stem, stem, title, or alias).
    """
    engine = _get_engine()
    page = engine.get_page(id)
    if not page:
        # ChatGPT expects a populated text field even when nothing is found.
        return {
            "id":       id,
            "title":    "Not found",
            "text":     f"No wiki page matches id '{id}'. Use `search` to find a valid id.",
            "url":      "",
            "metadata": {"found": "false"},
        }

    if sanitize.is_private(page):
        return {
            "id":       id,
            "title":    "Not found",
            "text":     f"No wiki page matches id '{id}'. Use `search` to find a valid id.",
            "url":      "",
            "metadata": {"found": "false"},
        }

    text = sanitize.redact(_truncate(page.body, max_chars=MAX_RESPONSE_CHARS))

    # metadata values are strings — ChatGPT's fetch schema types metadata as
    # an object of string values.
    metadata = {
        "folder":  page.folder,
        "stem":    page.stem,
        "tags":    ", ".join(_out_text_list(page.tags)),
        "aliases": ", ".join(_out_text_list(page.aliases)),
        "size_kb": str(round(page.size / 1024, 1)),
    }
    return {
        "id":       _page_id(page),
        "title":    _out_text(page.title),
        "text":     text,
        "url":      _page_url(page),
        "metadata": metadata,
    }


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def read_page(name: str, offset: int = 0, limit: int = 0) -> ReadPageToolOutput:
    """Read a specific wiki page by name, title, or alias.

    Args:
        name: Page identifier — stem (e.g., 'profile'), title ('Device Setup'), or alias ('Lovable Projects')
        offset: First body line to return, 0-based (default 0). Large transcript
                pages exceed any single response — page through them in windows.
        limit: Maximum body lines to return; 0 means no line limit (subject to
               the per-response character cap either way).
    """
    engine = _get_engine()
    page = engine.get_page(name)
    if page is not None and sanitize.is_private(page):
        page = None
    if not page:
        # Ambiguity is a different failure than absence: the page EXISTS but the
        # bare stem can't pick between folders. Private pages do not participate
        # in that calculus — one visible match resolves exactly as it would if
        # the private page did not exist.
        stem_lower = name.lower().strip()
        ambiguous = sorted(k for k in engine.pages if k.rsplit("/", 1)[-1] == stem_lower or k == stem_lower)
        if len(ambiguous) > 1:
            visible = [k for k in ambiguous if not sanitize.is_private(engine.pages[k])]
            if len(visible) > 1:
                hints = ", ".join(f"`{k}`" for k in visible)
                return _read_page_missing(
                    name,
                    visible,
                    f"`{name}` is ambiguous — it exists in multiple folders. Use a qualified name: {hints}",
                    ambiguous=True,
                )
            if len(visible) == 1:
                page = engine.pages[visible[0]]
        if page is None:
            suggestions = [
                s for s in engine.search(name, limit=10)
                if (candidate := engine.pages.get(s["page"])) is not None and not sanitize.is_private(candidate)
            ][:5]
            if suggestions:
                hints = ", ".join(f"`{s['page']}`" for s in suggestions)
                summary = f"Page `{name}` not found. Similar: {hints}"
            else:
                summary = f"Page `{name}` not found."
            return _read_page_missing(name, [s["page"] for s in suggestions], summary)

    offset = max(int(offset or 0), 0)
    limit = max(int(limit or 0), 0)
    lines = page.body.split("\n")
    total_lines = len(lines)
    end = (offset + limit) if limit else total_lines
    window_lines = lines[offset:end]
    windowed = offset > 0 or end < total_lines
    window_text = "\n".join(window_lines)
    # Char-cap truncation happens at a LINE boundary, never mid-line — that makes
    # the resume offset exact (counting lines before the cap) instead of something
    # the caller has to guess from the truncated text.
    lines_emitted = len(window_lines)
    truncated_chars = len(window_text) > MAX_RESPONSE_CHARS
    if truncated_chars:
        cut = window_text.rfind("\n", 0, MAX_RESPONSE_CHARS)
        if cut <= 0:
            cut = MAX_RESPONSE_CHARS
        lines_emitted = window_text[:cut].count("\n") + 1
        window_text = window_text[:cut]
    body = sanitize.redact(window_text)
    if truncated_chars:
        body += "\n\n[truncated — resume with read_page offset=next_offset]"
    has_more = end < total_lines or truncated_chars
    next_offset = (offset + lines_emitted) if has_more else None
    display_title = _out_text(page.title)
    display_tags = _out_text_list(page.tags)
    display_aliases = _out_text_list(page.aliases)
    summary = (
        f"# {display_title}\n"
        f"**File:** `{page.folder}/{page.stem}.md` · **Size:** {page.size:,} bytes · "
        f"**Tags:** {', '.join(display_tags)}\n\n---\n\n"
        f"{body}"
    )
    return {
        "found":   True,
        "query":   name,
        "suggestions": [],
        "page":    page.stem,
        "title":   display_title,
        "folder":  page.folder,
        "body":    body,
        "tags":    display_tags,
        "aliases": display_aliases,
        "size_kb": round(page.size / 1024, 1),
        "summary": summary,
        "total_lines": total_lines,
        "offset": offset,
        "lines_returned": lines_emitted,
        "has_more": has_more,
        "next_offset": next_offset,
        "ambiguous": False,
    }


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def get_backlinks(name: str) -> dict[str, Any]:
    """List every page that links TO the given page — the reverse of its wikilinks.

    Backlinks answer "what depends on this page?" before renaming, deleting,
    or restructuring, and surface context that forward links miss.

    Args:
        name: Page identifier — stem, title, or alias
    """
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()
    page = engine.get_page(name)
    if not page or sanitize.is_private(page):
        return {"found": False, "query": name, "backlinks": [], "summary": f"Page `{name}` not found."}

    target_key = engine.key_for(page.folder, page.stem)
    source_keys = sorted(engine.backlinks.get(target_key, set()))
    visible = []
    for key in source_keys:
        source = engine.pages.get(key)
        if source is None or sanitize.is_private(source):
            continue
        visible.append({"page": key, "title": _out_text(source.title)})

    lines = [f"## Backlinks to `{page.stem}` — {len(visible)} page(s) link here", ""]
    for v in visible:
        lines.append(f"- [[{v['page']}]] — {v['title']}")
    if not visible:
        lines.append("Nothing links here yet — this page is an island.")
    return {
        "found": True,
        "page": page.stem,
        "backlinks": visible,
        "summary": "\n".join(lines),
    }


def _resolve_link(engine: "WikiEngine", target: str) -> str | None:
    """Resolve a [[wikilink]] target to a unique page key (case-insensitive, alias-aware)."""
    if not target:
        return None
    key = target.lower().strip().strip("/").removesuffix(".md")
    if key in engine.pages:
        return key
    stem_matches = engine.stem_keys(key)
    if len(stem_matches) == 1:
        return stem_matches[0]
    if len(stem_matches) > 1:
        return None
    resolved = engine._resolve_name(key)
    if resolved and resolved in engine.pages:
        return resolved
    for variant in (key.replace(" ", "-"), key.replace("-", " "), key.replace("_", "-")):
        resolved = engine._resolve_name(variant)
        if resolved and resolved in engine.pages:
            return resolved
    return None


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def get_graph(focus: str = "", depth: int = 2, max_nodes: int = 120) -> dict[str, Any]:
    """Return the wiki knowledge graph — nodes (pages) and edges ([[wikilinks]]).

    Args:
        focus:     Optional page stem / alias to center the graph on. Empty = full graph.
        depth:     BFS hop count from focus (default 2). Ignored when focus is empty.
        max_nodes: Cap on number of nodes returned. Most-connected nodes win.

    Returns a dict with `nodes`, `links`, `focus`, `folders` — consumed by the graph widget.
    """
    engine = _get_engine()
    max_nodes = max(10, min(max_nodes, 300))

    # Build raw adjacency (stem -> set of connected stems)
    adj: dict[str, set] = defaultdict(set)
    for stem, page in engine.pages.items():
        if sanitize.is_private(page):
            continue
        for target in page.wikilinks:
            tgt = _resolve_link(engine, target)
            if tgt and tgt != stem and not sanitize.is_private(engine.pages[tgt]):
                adj[stem].add(tgt)
                adj[tgt].add(stem)

    # Pick the subset of nodes to include
    if focus:
        start = _resolve_link(engine, focus)
        if start is None or sanitize.is_private(engine.pages[start]):
            return {
                "focus":    focus,
                "nodes":    [],
                "links":    [],
                "folders":  {},
                "summary":  f"No page found for `{focus}`.",
            }
        # BFS out to `depth` hops
        included: set = {start}
        frontier = {start}
        for _ in range(max(0, depth)):
            nxt = set()
            for s in frontier:
                nxt.update(adj.get(s, set()))
            frontier = nxt - included
            included.update(frontier)
            if not frontier:
                break
        # Trim to max_nodes by degree, keeping start
        if len(included) > max_nodes:
            ordered = sorted(included, key=lambda s: (0 if s == start else 1, -len(adj.get(s, set())), s))
            included = set(ordered[:max_nodes])
        focus_stem = start
    else:
        # No focus: take the top N most-connected public pages
        ranked = sorted(
            (s for s in engine.pages if not sanitize.is_private(engine.pages[s])),
            key=lambda s: -len(adj.get(s, set())),
        )
        included = set(ranked[:max_nodes])
        focus_stem = ""

    # Build node + edge lists
    nodes = []
    for stem in sorted(included):
        page = engine.pages[stem]
        deg = sum(1 for t in adj.get(stem, set()) if t in included)
        nodes.append({
            "id":     stem,
            "label":  _out_text(page.title),
            "folder": page.folder,
            "degree": deg,
            "tags":   _out_text_list(page.tags[:4]),
            "size_kb": round(page.size / 1024, 1),
        })

    seen_pairs: set = set()
    links = []
    for stem in included:
        for tgt in adj.get(stem, set()):
            if tgt not in included:
                continue
            key = tuple(sorted([stem, tgt]))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            links.append({"source": key[0], "target": key[1], "strength": 1})

    folders: dict[str, int] = defaultdict(int)
    for n in nodes:
        folders[n["folder"]] += 1

    if focus_stem:
        summary = (
            f"Graph around **{focus_stem}** — {len(nodes)} nodes, "
            f"{len(links)} edges, depth {depth}."
        )
    else:
        summary = f"Full graph — top {len(nodes)} connected pages, {len(links)} edges."

    return {
        "focus":   focus_stem,
        "nodes":   nodes,
        "links":   links,
        "folders": dict(folders),
        "summary": summary,
    }



@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def open_questions(limit: int = 30) -> dict[str, Any]:
    """List every unresolved uncertainty marker in the wiki.

    The schema convention flags uncertainty with `> [!question]` and
    contradictions with `> [!contradiction]` — but without enumeration they
    were write-only: nobody could review what's open. This is the
    uncertainty-review surface.

    Args:
        limit: maximum markers returned (1..100)
    """
    limit = max(1, min(100, limit))
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    markers = []
    for stem, page in engine.pages.items():
        if sanitize.is_private(page):
            continue
        lines = page.body.splitlines()
        for idx, line in enumerate(lines):
            low = line.strip().lower()
            if low.startswith(">") and ("[!question]" in low or "[!contradiction]" in low):
                kind = "contradiction" if "[!contradiction]" in low else "question"
                # the content is usually the following line(s) of the blockquote
                content = ""
                for follow in lines[idx + 1:idx + 4]:
                    fs = follow.strip()
                    if fs.startswith(">"):
                        content = fs.lstrip("> ").strip()
                        if content:
                            break
                    elif fs:
                        break
                markers.append({
                    "page": stem,
                    "kind": kind,
                    "text": _out_text(content[:200]),
                })
                if len(markers) >= limit:
                    break
        if len(markers) >= limit:
            break

    qcount = sum(1 for m in markers if m["kind"] == "question")
    ccount = len(markers) - qcount
    summary = (
        f"{len(markers)} open marker(s) — {qcount} questions, {ccount} contradictions."
        if markers else "No open question or contradiction markers in the wiki."
    )
    return {"markers": markers, "questions": qcount, "contradictions": ccount, "summary": summary}


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def suggest_links(name: str, limit: int = 10) -> dict[str, Any]:
    """Find pages this page mentions in prose but never wikilinks.

    The knowledge graph only compounds when mentions are LINKED. A page that
    discusses 'Device Setup' in plain text without [[Device Setup]] is a dead
    end for navigation. This scans the page body for other pages' titles and
    aliases appearing unlinked.

    Args:
        name:  page identifier (stem, title, or alias)
        limit: maximum suggestions returned (1..50)
    """
    limit = max(1, min(50, limit))
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    page = engine.get_page(name)
    if not page or sanitize.is_private(page):
        return {"suggestions": [], "summary": f"Page `{name}` not found."}

    existing = {t.strip().lower() for t in page.wikilinks}
    # strip fenced code — mentions inside examples aren't prose
    body_lines, in_fence, fence_marker = [], False, ""
    for line in page.body.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            continue
        if not in_fence:
            body_lines.append(line)
    # remove existing wikilinks so a linked mention doesn't count
    prose = _WIKILINK_RE.sub(" ", "\n".join(body_lines)).lower()

    suggestions = []
    for stem, other in engine.pages.items():
        if other is page or sanitize.is_private(other):
            continue
        # Navigation scaffolding (index/changelog/log) is never a meaningful
        # link target — prose mentions of "the index" don't want [[index]].
        if other.stem.lower() in ("index", "changelog", "log"):
            continue
        names = {other.title.lower(), other.stem.lower().replace("-", " ")}
        names |= {str(a).strip().lower() for a in other.aliases}
        for candidate in names:
            if len(candidate) < 4:
                continue
            if candidate in existing:
                break
            if re.search(r"(?<![\w])" + re.escape(candidate) + r"(?![\w])", prose):
                # Confidence tiers: multi-word candidates ("device setup") are
                # near-unambiguous references — nobody writes that phrase
                # without meaning the thing. Single-word candidates ("drive",
                # "courses") collide with ordinary English; capitalization in
                # the source is the proper-noun signal that separates "uses
                # React" from "uses react" — the tool output must carry the
                # distinction honestly rather than present all matches equal.
                multiword = " " in candidate
                original_case = "\n".join(body_lines)
                capitalized = bool(re.search(r"(?<![\w])" + re.escape(candidate.capitalize()) + r"(?![\w])", original_case))
                confidence = "high" if multiword else ("medium" if capitalized else "low")
                suggestions.append({
                    "target": other.stem if other.folder == "root" else f"{other.folder}/{other.stem}",
                    "title": _out_text(other.title),
                    "matched": _out_text(candidate),
                    "confidence": confidence,
                })
                break
        if len(suggestions) >= limit:
            break

    summary = (
        f"{len(suggestions)} unlinked mention(s) in `{page.stem}`. "
        "Confidence: high = multi-word phrase (near-unambiguous), medium = "
        "single word capitalized in source (proper-noun usage), low = single "
        "common word — verify low-confidence matches against context before "
        "linking. Link only genuine narrative mentions — a name inside a table "
        "row that summarizes another page's contents is descriptive, not a "
        "navigation dead-end; over-linking makes the graph noisier, not richer."
        if suggestions else f"No unlinked mentions found in `{page.stem}`."
    )
    return {"page": page.stem, "suggestions": suggestions, "summary": summary}


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def list_tags() -> dict[str, Any]:
    """List every tag in the wiki with page counts, most-used first.

    Tags are the wiki's structured navigation layer — but without a way to
    enumerate them they were invisible metadata. Use with search or read_page
    to explore a topic cluster.
    """
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    counts: dict[str, int] = defaultdict(int)
    for page in engine.pages.values():
        if sanitize.is_private(page):
            continue
        for tag in page.tags:
            t = str(tag).strip().lower()
            if t:
                counts[t] += 1
    tags = [{"tag": _out_text(t), "pages": n} for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"tags": tags, "total": len(tags), "summary": f"{len(tags)} distinct tags across the wiki."}


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def pages_by_tag(tag: str, limit: int = 30) -> dict[str, Any]:
    """List pages carrying a given tag, alphabetically.

    Args:
        tag:   the tag to filter by (case-insensitive)
        limit: maximum pages returned (1..100)
    """
    if not tag or not tag.strip():
        return {"pages": [], "summary": "Error: tag is required."}
    if len(tag) > 200:
        return {"pages": [], "summary": "Error: tag too long."}
    limit = max(1, min(100, limit))
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    wanted = tag.strip().lower()
    rows = []
    for stem, page in engine.pages.items():
        if sanitize.is_private(page):
            continue
        if wanted in [str(t).strip().lower() for t in page.tags]:
            rows.append({"page": stem, "title": _out_text(page.title), "folder": page.folder})
    rows.sort(key=lambda r: r["page"])
    total = len(rows)
    rows = rows[:limit]
    summary = f"{total} page(s) tagged '{wanted}'" if rows else f"No pages tagged '{wanted}'."
    return {"pages": rows, "tag": wanted, "total": total, "summary": summary}


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def page_history(name: str, limit: int = 10) -> str:
    """Show the git commit history of a wiki page — when it changed and why.

    The wiki is git-backed, so every write leaves a commit: this is the real
    time dimension, far more precise than file mtimes. Pair with
    read_page_version to see what the page actually said at any point.

    Args:
        name:  Page identifier — stem, title, or alias.
        limit: Max commits to return (1..50, default 10).

    Requires GitHub credentials (the same token write tools use); read-only.
    """
    # Privacy before credentials: never even reach for the network on a
    # private page — and the wire-level privacy probes stay non-vacuous.
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if sanitize.is_private(page):
        return f"Page not found: {name}"
    writer, err = _require_writer()
    if err:
        return err
    limit = max(1, min(50, limit))
    rel = _rel_path_for(page)
    try:
        rows = await writer.get_file_history(rel, limit=limit)
    except GitHubWriteError as e:
        return f"Error: {e}"
    if not rows:
        return f"No commit history found for `{rel}` — the page may predate git tracking."
    # Follow renames backward: the atomic rename commit message is deterministic
    # ("wiki: rename <old> -> <new>"), so when the oldest visible commit is the
    # rename INTO this path, the page's earlier life lives under the old path —
    # one extra lookup per hop, bounded at 3 hops.
    followed = []
    cur_rel, hops = rel, 0
    while hops < 3:
        oldest_msg = (followed or rows)[-1]["message"] if (followed or rows) else ""
        m = re.match(r"wiki: rename (\S+) -> (\S+)", oldest_msg)
        if not m or m.group(2) != cur_rel:
            break
        try:
            older = await writer.get_file_history(m.group(1), limit=limit)
        except GitHubWriteError:
            break
        if not older:
            break
        # drop the rename commit of the old path if duplicated, append the rest
        followed = (followed or rows) + [r for r in older if r["message"] != oldest_msg]
        cur_rel = m.group(1)
        hops += 1
    if followed:
        rows = followed
    lines = [f"**History of `{page.stem}`** — {len(rows)} commit(s), newest first\n"]
    for r in rows:
        date = r["date"][:10] if r["date"] else "?"
        lines.append(f"- `{r['sha']}` {date} — {_sanitize_commit_message(r['message'], engine)}")
    lines.append("\nUse read_page_version with a sha to read the page at that commit.")
    return "\n".join(lines)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def read_page_version(name: str, sha: str) -> str:
    """Read a wiki page as it existed at a specific commit — time-travel reads.

    Args:
        name: Page identifier — stem, title, or alias.
        sha:  Commit sha (short or full) from page_history.

    Privacy gates apply exactly as for current reads: a private page's past
    content is just as private as its present.
    """
    # Privacy before credentials: never even reach for the network on a
    # private page — and the wire-level privacy probes stay non-vacuous.
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if sanitize.is_private(page):
        return f"Page not found: {name}"
    writer, err = _require_writer()
    if err:
        return err
    if not sha or not sha.strip():
        return "Error: sha is required — call page_history first to list commits."
    rel = _rel_path_for(page)
    try:
        content = await writer.get_file_at_ref(rel, sha.strip())
    except GitHubWriteError as e:
        return f"Error: {e}"
    if content is None:
        return f"No version of `{rel}` at `{sha}` — the page may not have existed yet, or the sha is wrong."
    if _historical_content_is_private(content, page):
        return f"No version of `{rel}` at `{sha}` — the page may not have existed yet, or the sha is wrong."
    redacted = sanitize.redact(content)
    return _truncate(f"# {_out_text(page.title)} @ {sha[:10]}\n\n{redacted}", max_chars=MAX_RESPONSE_CHARS)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def page_diff(name: str, sha: str) -> str:
    """Diff a wiki page's past version against its current content — what changed.

    Args:
        name: Page identifier — stem, title, or alias.
        sha:  Commit sha from page_history to compare against the present.

    Returns a unified diff (truncated for very large changes). The precise
    answer to 'what changed about X' — pair with page_history.
    """
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if sanitize.is_private(page):
        return f"Page not found: {name}"
    writer, err = _require_writer()
    if err:
        return err
    if not sha or not sha.strip():
        return "Error: sha is required — call page_history first to list commits."
    rel = _rel_path_for(page)
    try:
        old_content = await writer.get_file_at_ref(rel, sha.strip())
    except GitHubWriteError as e:
        return f"Error: {e}"
    if old_content is None:
        return f"No version of `{rel}` at `{sha}` — the page may not have existed yet."
    if _historical_content_is_private(old_content, page):
        return f"No version of `{rel}` at `{sha}` — the page may not have existed yet."
    # Current content: GitHub is authoritative (in-memory may lag other clients)
    try:
        current = await writer.get_file(rel)
    except GitHubWriteError as e:
        return f"Error: {e}"
    if current is None:
        return f"`{rel}` no longer exists on GitHub — deleted since `{sha[:10]}`."
    new_content, _sha = current
    if old_content == new_content:
        return f"No changes to `{page.stem}` since `{sha[:10]}` — content identical."
    import difflib
    diff = list(difflib.unified_diff(
        old_content.splitlines(), new_content.splitlines(),
        fromfile=f"{page.stem}@{sha[:10]}", tofile=f"{page.stem}@current",
        lineterm="", n=2,
    ))
    added = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
    header = f"**Diff of `{page.stem}`** — {sha[:10]} → current: +{added}/−{removed} lines\n\n```diff\n"
    body = "\n".join(sanitize.redact(l) for l in diff)
    return _truncate(header + body + "\n```", max_chars=MAX_RESPONSE_CHARS)


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def recent_changes(days: int = 7, limit: int = 20) -> dict[str, Any]:
    """List wiki pages modified within the last N days, newest first.

    Temporal queries are a core memory-server capability — "what changed this
    week" is how an agent orients itself at session start instead of
    re-reading the whole wiki.

    Args:
        days:  look-back window in days (1..90, default 7)
        limit: maximum pages returned (1..100, default 20)
    """
    days = max(1, min(90, days))
    limit = max(1, min(100, limit))
    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    cutoff = time.time() - days * 86400
    rows = []
    for stem, page in engine.pages.items():
        # Stat at query time: most construction sites (refresh-after-write)
        # never populate the mtime field, and the file is the truth anyway.
        try:
            mtime = page.path.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff and not sanitize.is_private(page):
            age_s = time.time() - mtime
            if age_s < 3600:
                ago = f"{int(age_s / 60)}m ago"
            elif age_s < 86400:
                ago = f"{age_s / 3600:.1f}h ago"
            else:
                ago = f"{age_s / 86400:.1f}d ago"
            rows.append({"page": stem, "title": _out_text(page.title), "folder": page.folder, "ago": ago, "mtime": mtime})
    rows.sort(key=lambda r: -r["mtime"])
    rows = rows[:limit]
    for r in rows:
        del r["mtime"]
    summary = f"{len(rows)} page(s) modified in the last {days}d" if rows else f"No pages modified in the last {days}d."
    return {"changes": rows, "days": days, "summary": summary}


@mcp_server.tool(
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def read_pages(names: list[str], max_chars_per_page: int = 2000) -> dict[str, Any]:
    """Read several wiki pages in one call — the batch form of read_page.

    Reference-server discipline: partial success is never disguised. Found
    pages carry their (truncated) content; missing names are listed in
    `skipped` AND reported in the summary text, never silently dropped.

    Args:
        names: page identifiers — stems, titles, or aliases (at most 10)
        max_chars_per_page: per-page body cap, 200..20000 (default 2000)
    """
    if not names:
        return {"pages": [], "skipped": [], "summary": "No page names given."}
    if len(names) > 10:
        return {"pages": [], "skipped": [], "summary": f"Error: at most 10 pages per call (got {len(names)})."}
    max_chars_per_page = max(200, min(20000, max_chars_per_page))

    engine = _get_engine()
    engine._prune_deleted_pages()
    engine._refresh_external_changes()

    pages_out: list[dict[str, Any]] = []
    skipped: list[str] = []
    for raw in names:
        name = str(raw).strip()[:200]
        if not name:
            continue
        page = engine.get_page(name)
        if not page:
            skipped.append(name)
            continue
        if sanitize.is_private(page):
            skipped.append(name)
            continue
        # Truncate at a line boundary like read_page does — mid-line cutoffs are
        # noise, and counting emitted lines exactly yields a usable resume offset.
        truncated = len(page.body) > max_chars_per_page
        if truncated:
            cut = page.body.rfind("\n", 0, max_chars_per_page)
            if cut <= 0:
                cut = max_chars_per_page
            window = page.body[:cut]
            lines_emitted = window.count("\n") + 1
        else:
            window = page.body
            lines_emitted = window.count("\n") + 1
        body = sanitize.redact(window)
        if truncated:
            body += f"\n\n[… truncated — resume with read_page offset={lines_emitted}]"
        pages_out.append({
            "page": page.stem, "title": _out_text(page.title), "folder": page.folder,
            "body": body, "private": False, "truncated": truncated,
            "total_lines": page.body.count("\n") + 1,
            "next_offset": lines_emitted if truncated else None,
        })

    lines = [f"## Batch read — {len(pages_out)} page(s)"]
    for p in pages_out:
        lines.append(f"\n### {p['title']} (`{p['folder']}/{p['page']}`){' [TRUNCATED]' if p['truncated'] else ''}{' [PRIVATE]' if p['private'] else ''}")
        lines.append(p["body"])
    if skipped:
        lines.append(f"\n**Skipped — not found:** {', '.join(f'`{s}`' for s in skipped)}")
    return {
        "pages": pages_out,
        "skipped": skipped,
        "summary": "\n".join(lines),
    }


# ---------------------------------------------------------------------------
# Status helpers — git + filesystem metadata for get_status / wiki://status
# ---------------------------------------------------------------------------

def _historical_content_is_private(content: str, current_page: WikiPage) -> bool:
    """Evaluate privacy markers carried by a historical page snapshot.

    Current visibility alone is insufficient for time-travel reads: a page can
    be public today while an older revision still carries `private: true` or a
    private tag. Folder/stem inheritance comes from the resolved current page;
    historical frontmatter supplies the snapshot-specific markers.
    """
    frontmatter, _body = WikiEngine._parse_frontmatter(content or "")
    tags = frontmatter.get("tags", [])
    if isinstance(tags, str):
        tags = [part.strip() for part in tags.split(",") if part.strip()]
    elif not isinstance(tags, list):
        tags = []
    snapshot = SimpleNamespace(
        frontmatter=frontmatter,
        tags=tags,
        stem=current_page.stem,
        folder=current_page.folder,
    )
    return sanitize.is_private(snapshot)


def _sanitize_commit_message(message: str, engine: WikiEngine) -> str:
    """Redact credential material and private page paths from git metadata."""
    sanitized = sanitize.redact(message or "")
    private_paths: set[str] = set()
    for page in engine.pages.values():
        if not sanitize.is_private(page):
            continue
        rel = f"{page.stem}.md" if page.folder == "root" else f"{page.folder}/{page.stem}.md"
        private_paths.update({rel, f"wiki/{rel}", page.stem})
    sensitive_folders = "|".join(sorted(sanitize.PRIVATE_FOLDERS))
    sanitized = re.sub(
        rf"(?<![\w])(?:{sensitive_folders})(?:/[^\s→]+)?",
        "[private-path]",
        sanitized,
        flags=re.IGNORECASE,
    )
    # Exact private-page replacement happens after folder redaction so the
    # placeholder itself is never re-scanned as the word "private".
    for token in sorted(private_paths, key=len, reverse=True):
        if token:
            sanitized = sanitized.replace(token, "[private-page]")
    return sanitized


def _get_git_info() -> dict[str, Any]:
    """Best-effort git metadata; falls back to Render env vars when .git is absent."""
    repo_root = WIKI_DIR.parent
    info = {
        "branch": os.environ.get("RENDER_GIT_BRANCH") or os.environ.get("GITHUB_BRANCH", "main"),
        "commit": os.environ.get("RENDER_GIT_COMMIT") or "unknown",
        "message": "unknown",
        "author": "unknown",
        "date": "unknown",
        "dirty": False
    }
    try:
        # Branch
        r_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root), capture_output=True, text=True, timeout=5
        )
        if r_branch.returncode == 0:
            info["branch"] = r_branch.stdout.strip()
            
        # Commit info
        r_log = subprocess.run(
            ["git", "log", "-1", "--format=%H%n%s%n%an%n%ad"],
            cwd=str(repo_root), capture_output=True, text=True, timeout=5
        )
        if r_log.returncode == 0:
            lines = r_log.stdout.strip().split("\n")
            if len(lines) >= 1: info["commit"] = lines[0]
            if len(lines) >= 2: info["message"] = _sanitize_commit_message(lines[1], _get_engine())
            if len(lines) >= 3: info["author"] = lines[2]
            if len(lines) >= 4: info["date"] = lines[3]
            
        # Dirty check
        r_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root), capture_output=True, text=True, timeout=5
        )
        if r_status.returncode == 0:
            info["dirty"] = bool(r_status.stdout.strip())
    except Exception:
        pass
    return info


def _get_recent_changelog() -> list[str]:
    """Recent public changelog headings, hidden entirely if the changelog is private."""
    try:
        page = _get_engine().get_page("changelog")
        if not page or sanitize.is_private(page):
            return []
        entries = re.findall(r"^##\s*(.+?)(?:\r?\n|\Z)", page.body, re.M)
        return [sanitize.redact(entry) for entry in entries[:5]]
    except Exception:
        return []


def _get_recently_modified_files() -> list[dict[str, Any]]:
    files = []
    try:
        public_paths = _public_page_rel_paths(_get_engine())
        for p in WIKI_DIR.rglob("*.md"):
            if any(part in WikiEngine._NOISE_DIRS for part in p.parts):
                continue
            if p.is_file() and p.name != "changelog.md" and p.name != "index.md":
                mtime = p.stat().st_mtime
                rel_path = p.relative_to(WIKI_DIR).as_posix()
                if rel_path in public_paths:
                    files.append({"rel_path": rel_path, "mtime": mtime})
        files.sort(key=lambda x: x["mtime"], reverse=True)
        
        # format time ago
        now = time.time()
        for f in files[:5]:
            dt = now - f["mtime"]
            if dt < 60:
                f["ago"] = "just now"
            elif dt < 3600:
                f["ago"] = f"{int(dt // 60)}m ago"
            elif dt < 86400:
                f["ago"] = f"{int(dt // 3600)}h ago"
            else:
                f["ago"] = f"{int(dt // 86400)}d ago"
            # remove raw mtime from output to keep clean
            del f["mtime"]
        return files[:5]
    except Exception:
        return []


def _get_wiki_stats() -> dict[str, Any]:
    engine = _get_engine()
    public_pages = _public_pages(engine)
    folders = _public_folder_counts(engine)
    total_pages = len(public_pages)
    total_size = sum(len(page.content.encode("utf-8")) for page in public_pages)

    return {
        "total_pages": total_pages,
        "visibility_scope": "public",
        "total_size_kb": round(total_size / 1024, 1),
        "folders": [{"name": k, "page_count": v} for k, v in sorted(folders.items(), key=lambda x: x[1], reverse=True)]
    }


@mcp_server.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def refresh_wiki() -> str:
    """Pull the latest vault from GitHub and reload the index, right now.

    Use when the wiki was edited outside this session — the GitHub web UI,
    another machine, another agent — and reads should reflect it immediately
    instead of waiting for the periodic rehydrate cycle. Memory-first writes
    are never lost: they are already on GitHub, so the pull includes them;
    a write landing mid-pull skips the swap rather than dropping it.
    Requires GITHUB_TOKEN + GITHUB_REPO. No-op safe: a corrupt or truncated
    upstream snapshot is rejected (never swaps away half the vault)."""
    if not _hydrate_enabled():
        return "Refresh unavailable: no GITHUB_TOKEN/GITHUB_REPO configured — serving the local vault only."
    outcome = await asyncio.to_thread(_attempt_refresh)
    if outcome.get("refreshed"):
        return (f"Refreshed from GitHub: {outcome['pages']} pages"
                f" (was {outcome['previous_pages']}, {outcome['mtimes_carried']} unchanged mtimes carried).")
    if outcome.get("skipped"):
        return f"Refresh skipped: {outcome['skipped']} — the in-memory index is already newer. Try again in a few seconds."
    if outcome.get("rejected"):
        return f"Refresh REJECTED: {outcome['rejected']}. Serving the existing index."
    return f"Refresh failed: {outcome.get('error', 'unknown error')} — serving the existing index."


@mcp_server.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def get_status() -> dict[str, Any]:
    """Wiki health snapshot: git state, page counts, recent changelog + file edits."""
    git_info = _get_git_info()
    wiki_stats = _get_wiki_stats()
    changelog = _get_recent_changelog()
    modified = _get_recently_modified_files()

    return {
        "status": "ok",
        "git": git_info,
        "wiki": wiki_stats,
        "recent_changes": {
            "changelog": changelog,
            "modified_files": modified
        },
    }


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def list_pages(folder: str = "") -> str:
    """List all wiki pages, optionally filtered by folder.

    Args:
        folder: Folder name — personal, people, topics, projects, academics, etc. (or empty for all)
    """
    engine = _get_engine()
    pages = [
        p for p in engine.list_pages(folder)
        if (page := engine.pages.get(p["page"])) is not None and not sanitize.is_private(page)
    ]
    if not pages:
        folders = _public_folder_counts(engine)
        folder_list = ", ".join(f"`{f}` ({c})" for f, c in folders.items())
        return f"No pages in `{folder}`. Available folders: {folder_list}"

    # Bounded listing (reference-server pattern): a large vault must not dump
    # hundreds of entries into one response. Cap explicitly and say how to
    # narrow — never silently partial.
    LIST_CAP = 200
    total = len(pages)
    capped = total > LIST_CAP
    shown = pages[:LIST_CAP] if capped else pages

    header = f"**{total} pages**" + (f" in `{folder}/`" if folder else "")
    if capped:
        header += f" — showing first {LIST_CAP}; pass a `folder` to narrow"
    lines = [header + "\n"]
    current_folder = ""
    for p in shown:
        if p["folder"] != current_folder:
            current_folder = p["folder"]
            lines.append(f"\n### {current_folder}/")
        tags = f" · {', '.join(_out_text_list(p['tags']))}" if p["tags"] else ""
        lines.append(f"- **{p['page']}** — {_out_text(p['title'])} ({p['size_kb']} KB{tags})")
    return "\n".join(lines)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def get_people(name: str = "") -> str:
    """Get information about a person — family, friends, clients, classmates.

    Args:
        name: Person name (e.g., 'jordan'). Empty for people index.
    """
    engine = _get_engine()

    if not name:
        page = engine.get_page("people-index")
        if page and not sanitize.is_private(page):
            return sanitize.safe_content(page)
        return "People index not found."

    # Try direct page match in people folder
    for stem, page in engine.pages.items():
        if page.folder == "people" and name.lower() in stem.lower() and not sanitize.is_private(page):
            return sanitize.safe_content(page)

    # Search people folder
    results = engine.search(name, folder="people")
    for result in results:
        page = engine.get_page(result["page"])
        if page and not sanitize.is_private(page):
            return sanitize.safe_content(page)

    # Broader search
    results = engine.search(name, limit=5)
    public_mentions = []
    for r in results:
        mentioned = engine.pages.get(r["page"])
        if mentioned is not None and not sanitize.is_private(mentioned):
            public_mentions.append(r)
    if public_mentions:
        lines = [f"No dedicated page for '{name}'. Found mentions in:\n"]
        for r in public_mentions:
            lines.append(f"- **{r['page']}** ({r['folder']}): {sanitize.redact(r['excerpt'][:150])}")
        return "\n".join(lines)

    return f"No information found about '{name}'."


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def get_stats() -> str:
    """Get overall wiki statistics — page counts and folder breakdown."""
    engine = _get_engine()
    public_pages = _public_pages(engine)
    folders = _public_folder_counts(engine)
    total_size = sum(len(page.content.encode("utf-8")) for page in public_pages)

    lines = [
        "# Wiki Brain — Statistics\n",
        "| Metric | Value |",
        "|--------|-------|",
        f"| **Model-visible pages** | {len(public_pages)} |",
        f"| **Model-visible size** | {total_size / 1024 / 1024:.2f} MB |",
        f"| **Folders with visible pages** | {len(folders)} |",
    ]
    lines.extend(["", "## Pages by Folder\n"])
    for folder, count in folders.items():
        lines.append(f"- **{folder}/** — {count} pages")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# MCP resources — static URIs some clients prefetch at connect time
# ---------------------------------------------------------------------------

@mcp_server.resource("wiki://index")
def resource_index() -> str:
    """Navigation hub — returns the wiki index page."""
    engine = _get_engine()
    page = engine.get_page("index")
    return sanitize.safe_content(page) if page and not sanitize.is_private(page) else "Index not found."
@mcp_server.resource("wiki://page/{name}")
def resource_page(name: str) -> str:
    """Any wiki page as a first-class resource — clients can subscribe to or
    reference pages directly instead of tool-calling read_page. Same privacy
    boundary: private pages return the placeholder, everything is redacted."""
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page `{name}` not found."
    if sanitize.is_private(page):
        return f"Page `{name}` not found."
    title = _out_text(page.title or page.stem)
    return sanitize.redact(f"# {title}\n\n{page.body}")


@mcp_server.resource("wiki://status")
async def resource_status() -> str:
    """System status — git details, wiki metrics, recent activity."""
    status_data = await get_status()
    lines = [
        "# Wiki System Status",
        "",
        "## Git Repository Info",
        f"- **Branch**: {status_data['git']['branch']}",
        f"- **Latest Commit**: `{status_data['git']['commit'][:8]}` by {status_data['git']['author']}",
        f"- **Date**: {status_data['git']['date']}",
        f"- **Commit Message**: *{status_data['git']['message']}*",
        f"- **Dirty (Local Changes)**: {'Yes' if status_data['git']['dirty'] else 'No'}",
        "",
        "## Wiki Knowledge Base Stats",
        f"- **Model-visible Pages**: {status_data['wiki']['total_pages']}",
        f"- **Total Size**: {status_data['wiki']['total_size_kb']} KB",
        "- **Folders Page Count**:",
    ]
    for folder in status_data['wiki']['folders']:
        lines.append(f"  - `{folder['name']}/`: {folder['page_count']} pages")
    
    lines.append("")
    lines.append("## Recent Activity Log (changelog.md)")
    for entry in status_data['recent_changes']['changelog']:
        lines.append(f"- {entry}")
        
    lines.append("")
    lines.append("## Recently Modified Files on Disk")
    for file in status_data['recent_changes']['modified_files']:
        lines.append(f"- `wiki/{file['rel_path']}` (modified {file['ago']})")
        
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Prompts — curated workflow templates (the third MCP primitive)
#


@mcp_server.prompt(
    title="Create a schema-conformant wiki page",
    description="Guidance for creating a page that follows the wiki schema in CLAUDE.md — frontmatter, wikilinks, citations.",
)
def prompt_create_page(topic: str, folder: str = "topics") -> str:
    """Template for well-formed page creation."""
    return f"""Create a wiki page about **{topic}** in the `{folder}/` folder, following the wiki schema exactly:

1. **Frontmatter** — yaml with title, tags (list), created/updated (YYYY-MM-DD today), sources.
2. **Structure** — `# Title` first line, then sections with `##` headings. Lead with a one-line summary.
3. **Cross-references** — link related entities with `[[Page Name]]` wikilinks; create stubs for important new entities.
4. **Citations** — `(Source: filename)` for anything traceable to a raw source.
5. **Uncertainty** — flag open questions with `> [!question]` callouts.

Use the `create_page` tool. Afterward, update `wiki/index.md` if the page is a major entry point, and keep the changelog habit: append to `wiki/changelog.md`."""


@mcp_server.prompt(
    title="Ingest a raw source into the wiki",
    description="Full ingest workflow — read source, summarize, update entity pages, index and changelog.",
)
def prompt_ingest_source(source_path: str) -> str:
    """Template for the CLAUDE.md ingest workflow."""
    return f"""Ingest the raw source at `{source_path}` into the wiki, following the schema workflow:

1. **Read** the source completely — never modify it (raw sources are immutable).
2. **Summarize** into `wiki/sources/` if the source is substantial.
3. **Update related pages** — find affected entities with `search`, extend them rather than duplicating.
4. **Create entity pages** for new people, projects, or concepts that appear.
5. **Cross-link** everything with `[[wikilinks]]` in both directions where sensible.
6. **Update** `wiki/index.md` (if the source changes the wiki's map) and append to `wiki/changelog.md`.

Prefer depth over breadth. Flag anything uncertain with `> [!question]`."""


@mcp_server.prompt(
    title="Review wiki health and fix issues",
    description="Runs the health check and guides repair of broken links, malformed frontmatter, and duplicates.",
)
def prompt_wiki_maintenance() -> str:
    """Template for a maintenance pass."""
    return """Perform a wiki maintenance pass:

1. Run `wiki_health_check` and triage every reported issue.
2. **Broken wikilinks** — search for the intended target with `search`; fix the link or create the missing stub page.
3. **Malformed frontmatter** — correct yaml to the schema (title, tags, created, updated, sources).
4. **Duplicate pages** — merge content into the canonical page, redirect or delete the copy with `delete_page` (destructive — confirm which is canonical first). Intentional overlap (archive dumps vs topical reorganizations) is documented with `overlap_acknowledged` frontmatter instead.
5. **Stale content removal** — use `remove_lines` for exact blocks and `replace_section` for whole sections; reserve `update_page` for full rewrites.
6. Verify with `wiki_health_check` again — every fix must reduce the issue count, never introduce new ones."""


@mcp_server.prompt(
    title="Answer from the wiki with citations",
    description="Search-first question answering — every claim traceable to a wiki page.",
)
def prompt_answer_question(question: str) -> str:
    """Template for grounded question answering."""
    return f"""Answer this question using the wiki as the source of truth: **{question}**

Method:
1. `search` for the key entities and terms in the question.
2. `read_page` the most relevant hits — follow their `[[wikilinks]]` for context.
3. Answer ONLY what the wiki supports. Cite pages as [[Page Name]] inline.
4. If the wiki doesn't cover it, say so explicitly — never invent content. Suggest what source would need to be ingested to answer it.
5. If the answer reveals stale or contradictory wiki content, flag it with the specific pages involved."""


@mcp_server.prompt(
    title="Sync wiki with Notion",
    description="Guided Notion mirror setup and sync — dry-run first.",
)
def prompt_notion_sync(direction: str = "both") -> str:
    """Template for the Notion mirror workflow."""
    return f"""Sync the wiki with the Notion mirror (direction: {direction}):

1. Run `notion_sync_status` first — if not configured, guide the user to set NOTION_TOKEN and NOTION_DATABASE_ID per docs/NOTION.md.
2. Always dry-run before applying: `notion_sync_push` with dry_run=true, review the planned creates/updates/skips.
3. Apply only after reviewing the dry-run output — rerun with dry_run=false.
4. Content flows through the privacy boundary in both directions — private wiki pages never leave the local vault.

Remember: the wiki is the source of truth for structure; Notion is a viewing/editing mirror."""


# ---------------------------------------------------------------------------
# Write tools — GitHub-backed (optional; require GITHUB_TOKEN + GITHUB_REPO)
#
# Every write follows the same pattern:
#   1. Commit to GitHub (source of truth on Render)
#   2. Mirror to local wiki/ (dev working tree)
#   3. Patch WikiEngine indexes (_index_page / _deindex_page)
# ---------------------------------------------------------------------------

# Lazy import — server starts in read-only mode if writer.py is missing.
try:
    from writer import get_writer, GitHubWriteError  # type: ignore
except ImportError:  # pragma: no cover
    get_writer = None  # type: ignore
    GitHubWriteError = RuntimeError  # type: ignore

# Optional Notion mirror — server runs fine without it (no NOTION_TOKEN = no-op).
try:
    from notion_sync import (  # type: ignore
        push_file_if_configured,
        delete_file_if_configured,
        NotionSync,
        NotionSyncError,
    )
except ImportError:  # pragma: no cover
    push_file_if_configured = None  # type: ignore
    delete_file_if_configured = None  # type: ignore
    NotionSync = None  # type: ignore
    NotionSyncError = RuntimeError  # type: ignore


async def _maybe_notion_push(rel_path: str) -> str:
    """Best-effort Notion mirror after a GitHub write. Never blocks the write."""
    if push_file_if_configured is None:
        return ""
    try:
        msg = await push_file_if_configured(rel_path)
        return f"\nNotion: {msg}" if msg else ""
    except Exception as e:  # pragma: no cover - network/runtime guard
        log.warning("[notion] push failed for %s: %s", rel_path, e)
        return f"\nNotion: sync skipped ({e})"


def _rel_path_for(page: WikiPage) -> str:
    """Convert an absolute page path into a repo-relative POSIX path (wiki/folder/name.md)."""
    rel = page.path.relative_to(WIKI_DIR)
    return "wiki/" + rel.as_posix()


# ---------------------------------------------------------------------------
# Folder + index helpers (shared by page/folder write tools)
# ---------------------------------------------------------------------------

# LEARN: Folder validation stops path tricks like "../secrets" from reaching the file system.
_FOLDER_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_PROTECTED_FOLDERS = frozenset({"root"})


def _normalize_folder(folder: str) -> str:
    """Strip slashes and normalize separators to forward slashes."""
    return folder.strip().strip("/").replace("\\", "/")


def _validate_folder_path(folder: str) -> str | None:
    """Return an error message when folder is invalid, else None."""
    folder = _normalize_folder(folder)
    if not folder:
        return "folder path is required"
    if folder in _PROTECTED_FOLDERS:
        return f"'{folder}' is reserved — use a named subfolder (e.g. people, topics)"
    if ".." in folder.split("/"):
        return "folder path must not contain '..'"
    for segment in folder.split("/"):
        if not segment or not _FOLDER_SEGMENT_RE.match(segment):
            return (
                f"invalid folder segment '{segment}' — use lowercase letters, "
                "numbers, hyphens, underscores; each segment must start with a letter or digit"
            )
    return None


def _normalize_page_name(name: str) -> str:
    """Strip whitespace, edge slashes and a trailing .md extension."""
    return name.strip().strip("/").removesuffix(".md")


def _validate_page_name(name: str) -> str | None:
    """Return an error message when a page stem is invalid, else None."""
    if not name:
        return "page name is required"
    if not _FOLDER_SEGMENT_RE.match(name):
        return (
            f"invalid page name '{name}' — use lowercase letters, numbers, hyphens, "
            "underscores; must start with a letter or digit (no '/', '\\' or '..')"
        )
    return None


def _folder_rel(folder: str) -> str:
    """Filesystem folder fragment; the synthetic root label means wiki/ itself."""
    return "" if folder in ("", ".", "root") else _normalize_folder(folder)


def _local_folder_path(folder: str) -> Path:
    """Resolve wiki/<folder> and refuse paths that escape WIKI_DIR."""
    root = WIKI_DIR.resolve()
    path = (root / _folder_rel(folder)).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"path escapes wiki directory: {folder}")
    return path


def _local_page_path(folder: str, name: str) -> Path:
    """Resolve wiki/<folder>/<name>.md and refuse paths that escape WIKI_DIR."""
    path = (_local_folder_path(folder) / f"{name}.md").resolve()
    if not path.is_relative_to(WIKI_DIR.resolve()):
        raise ValueError(f"path escapes wiki directory: {folder}/{name}.md")
    return path


def _pages_in_folder(engine: WikiEngine, folder: str) -> list[WikiPage]:
    """All indexed pages in a folder, including nested child folders."""
    folder = _normalize_folder(folder)
    return [
        p for p in engine.pages.values()
        if p.folder == folder or p.folder.startswith(folder + "/")
    ]


def _csv_env(name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]


def _write_folder_allowed(folder: str) -> bool:
    """Optional write allowlist: comma-separated folder prefixes in WIKI_WRITE_ALLOW_FOLDERS."""
    allowed = [_normalize_folder(p).lower() for p in _csv_env("WIKI_WRITE_ALLOW_FOLDERS")]
    if not allowed:
        return True
    folder = _normalize_folder(folder).lower()
    return any(folder == prefix or folder.startswith(prefix + "/") for prefix in allowed)


def _protected_page_tokens() -> set[str]:
    """Pages protected from destructive writes. Defaults to index/changelog; 'none' disables."""
    raw = os.environ.get("WIKI_PROTECTED_PAGES")
    tokens = _csv_env("WIKI_PROTECTED_PAGES") if raw is not None else ["index", "changelog"]
    if any(t.lower() == "none" for t in tokens):
        return set()
    return {t.lower().removesuffix(".md").strip("/") for t in tokens}


def _is_protected_page(page: WikiPage) -> bool:
    tokens = _protected_page_tokens()
    key = WikiEngine.key_for(page.folder, page.stem).lower()
    return page.stem.lower() in tokens or key in tokens


def _write_guard_folder(folder: str) -> str | None:
    if not _write_folder_allowed(folder):
        return f"writes to folder '{_normalize_folder(folder)}' are disabled by WIKI_WRITE_ALLOW_FOLDERS"
    return None


def _write_guard_page(page: WikiPage, *, destructive: bool = False) -> str | None:
    if msg := _write_guard_folder(page.folder):
        return msg
    if destructive and _is_protected_page(page):
        return f"page '{WikiEngine.key_for(page.folder, page.stem)}' is protected from destructive writes"
    return None


def _write_guard_pages(pages: list[WikiPage], *, destructive: bool = False) -> str | None:
    for page in pages:
        if msg := _write_guard_page(page, destructive=destructive):
            return msg
    return None


def _local_folder_exists(folder: str) -> bool:
    """True if wiki/<folder>/ exists on disk with any entries."""
    try:
        path = _local_folder_path(folder)
    except ValueError:
        return False
    return path.is_dir() and any(path.iterdir())


def _index_page_in_engine(engine: WikiEngine, page: WikiPage) -> None:
    """Add or replace a page in name_map + inverted word index (mirrors _load logic)."""
    page.body_lower = page.body.casefold()
    page.title_lower = page.title.casefold()
    page_key = WikiEngine.key_for(page.folder, page.stem)
    engine.pages[page_key] = page

    for name in [page.stem, page.title] + list(page.aliases or []):
        key = name.lower().strip()
        if not key:
            continue
        engine.name_map[key] = page_key
        engine.name_map[key.replace(" ", "-")] = page_key
        engine.name_map[key.replace("-", " ")] = page_key

    words = set(_word_tokens(page.body))
    title_words = set(_word_tokens(page.title))
    stem_words = set(_word_tokens(page.stem.replace("-", " ")))
    tag_words: set[str] = set()
    for tag in page.tags or []:
        tag_words.update(_word_tokens(str(tag)))

    important = title_words | stem_words | tag_words
    engine.stem_words[page_key] = important
    for word in words | important:
        engine.word_index[word].add(page_key)
    engine._forms_by_len = None


def _deindex_page_in_engine(engine: WikiEngine, page: WikiPage) -> None:
    """Remove a page from the in-memory index (pages, aliases, search tokens)."""
    page_key = WikiEngine.key_for(page.folder, page.stem)
    engine.pages.pop(page_key, None)

    names = {page.stem, page.title, *list(page.aliases or [])}
    keys_to_drop = [k for k, v in engine.name_map.items() if v == page_key]
    for key in keys_to_drop:
        engine.name_map.pop(key, None)
    for name in names:
        key = name.lower().strip()
        if engine.name_map.get(key) == page_key:
            engine.name_map.pop(key, None)

    body_words = set(_word_tokens(page.body))
    for word in body_words | engine.stem_words.pop(page_key, set()):
        if page_key in engine.word_index.get(word, set()):
            engine.word_index[word].discard(page_key)
            if not engine.word_index[word]:
                engine.word_index.pop(word, None)
    engine._forms_by_len = None


def _broken_links_warning(engine: WikiEngine, content: str, self_key: str = "") -> str:
    """Detect wikilinks in freshly written content that resolve to nothing.

    Write-time is when broken links are cheapest to fix — the author is right
    there. Returns "" when clean, else a warning naming the unresolvable
    targets so the caller can append it to the tool response.
    """
    broken: list[str] = []
    for m in _WIKILINK_RE.finditer(content):
        target = m.group(1).strip()
        resolved = engine._resolve_name(target)
        if resolved is None:
            if target not in broken:
                broken.append(target)
    if not broken:
        return ""
    shown = ", ".join(f"[[{b}]]" for b in broken[:8])
    extra = f" and {len(broken) - 8} more" if len(broken) > 8 else ""
    return f" — WARNING: {len(broken)} link(s) resolve to no page: {shown}{extra}. Create the target pages or fix the links."


def _refresh_page_in_engine(engine: WikiEngine, page: WikiPage, full_content: str) -> None:
    """Replace a page's parsed state and refresh every derived search index."""
    _deindex_page_in_engine(engine, page)
    fm, body = WikiEngine._parse_frontmatter(full_content)
    aliases = fm.get("aliases", [])
    if isinstance(aliases, str):
        aliases = [aliases]
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]

    page.body = body
    page.content = full_content
    page.size = len(full_content)
    page.frontmatter = fm
    page.title = fm.get("title", page.title)
    page.aliases = aliases
    page.tags = tags
    page.wikilinks = _extract_wikilinks(body)
    _index_page_in_engine(engine, page)
    engine._rebuild_backlinks()


def _ensure_local_folder(folder: str) -> Path:
    """Create wiki/<folder>/ on disk if missing."""
    path = _local_folder_path(folder)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _delete_local_folder(folder: str) -> None:
    """Remove wiki/<folder>/ from disk (best-effort)."""
    try:
        path = _local_folder_path(folder)
    except ValueError:
        return
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        _absorb_self_write()


def _rename_local_folder(old_folder: str, new_folder: str) -> None:
    """Rename wiki/<old>/ to wiki/<new>/ on disk (best-effort)."""
    try:
        old_path = _local_folder_path(old_folder)
        new_path = _local_folder_path(new_folder)
    except ValueError:
        return
    if old_path.is_dir():
        new_path.parent.mkdir(parents=True, exist_ok=True)
        if new_path.exists():
            shutil.rmtree(new_path, ignore_errors=True)
        old_path.rename(new_path)
        _absorb_self_write()


def _require_writer():
    """Gate all write tools — returns (writer, None) or (None, error_message)."""
    if get_writer is None:
        return None, "Error: write tools not available (writer module missing)."
    try:
        return get_writer(), None
    except GitHubWriteError as e:
        return None, f"Error: {e}"


# --- Folder CRUD ---

@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def create_folder(
    folder: str,
    reason: str = "",
    create_index_page: bool = False,
    index_name: str = "",
    index_content: str = "",
    index_title: str = "",
    tags: list[str] | None = None,
) -> str:
    """Create a new wiki folder on GitHub (and local disk).

    Folders are path prefixes under wiki/. Git does not track empty directories,
    so by default a small .gitkeep marker file is committed.

    Args:
        folder:            Target folder path (e.g. 'notes', 'work/projects').
        reason:            Optional audit note for the Git commit message.
        create_index_page: When True, create the first .md page instead of .gitkeep.
        index_name:        Page stem when create_index_page=True (required then).
        index_content:     Markdown body for the index page (default: '# Index').
        index_title:       Optional frontmatter title for the index page.
        tags:              Optional frontmatter tags for the index page.

    Use create_page afterward to add more pages inside the folder.
    """
    writer, err = _require_writer()
    if err:
        return err

    folder = _normalize_folder(folder)
    if msg := _validate_folder_path(folder):
        return f"Error: {msg}"

    if create_index_page:
        index_name = _normalize_page_name(index_name)
        if not index_name:
            return "Error: index_name is required when create_index_page=True."
        if msg := _validate_page_name(index_name):
            return f"Error: {msg}"
    if msg := _write_guard_folder(folder):
        return f"Error: {msg}"

    try:
        result = await writer.create_wiki_folder(
            folder,
            index_name=index_name if create_index_page else None,
            index_body=index_content or "# Index\n",
            index_title=index_title or None,
            index_tags=tags,
            reason=reason,
        )
    except GitHubWriteError as e:
        return f"Error: {e}"

    _ensure_local_folder(folder)
    engine = _get_engine()

    if create_index_page:
        from writer import _build_page, extract_page_meta

        body = index_content or "# Index\n"
        pmeta = extract_page_meta(body)
        final_title = index_title or index_name.replace("-", " ").title()
        all_tags: list[str] = list(tags or []) + pmeta.get("hashtag_tags", [])
        all_tags = list(dict.fromkeys(all_tags))[:12]
        full_content = _build_page(body, index_title or None, all_tags or None)
        _write_local_copy(folder, index_name, full_content)

        page = WikiPage(
            path=WIKI_DIR / folder / f"{index_name}.md",
            stem=index_name,
            folder=folder,
            title=final_title,
            aliases=[],
            tags=all_tags,
            content=full_content,
            body=body,
            size=len(full_content),
            frontmatter={"title": final_title, "tags": all_tags},
            wikilinks=pmeta["wikilinks"],
        )
        _index_page_in_engine(engine, page)
        commit_url = result.get("commit", {}).get("html_url", "")
        return f"Created folder `{folder}/` with index page `{index_name}.md`\n{commit_url}"

    marker = WIKI_DIR / folder / ".gitkeep"
    marker.write_text("# Wiki folder placeholder\n", encoding="utf-8")
    commit_url = result.get("commit", {}).get("html_url", "")
    return f"Created empty folder `{folder}/` (.gitkeep marker)\n{commit_url}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def delete_folder(folder: str, reason: str) -> str:
    """Delete a wiki folder and every file inside it (pages, markers, nested paths).

    Args:
        folder: Folder path to remove (e.g. 'drafts', 'archive/old').
        reason: Required audit reason (included in Git commit messages).

    This is destructive — all pages in the folder are permanently removed from GitHub.
    """
    if not reason or not reason.strip():
        return "Error: reason is required for folder deletion."

    writer, err = _require_writer()
    if err:
        return err

    folder = _normalize_folder(folder)
    if msg := _validate_folder_path(folder):
        return f"Error: {msg}"
    if msg := _write_guard_folder(folder):
        return f"Error: {msg}"

    engine = _get_engine()
    pages = _pages_in_folder(engine, folder)
    page_count = len(pages)
    if msg := _write_guard_pages(pages, destructive=True):
        return f"Error: {msg}"

    try:
        deleted_paths = await writer.delete_wiki_folder_atomic(folder, reason=reason)
    except GitHubWriteError as e:
        return f"Error: {e}"

    for page in pages:
        _deindex_page_in_engine(engine, page)

    _delete_local_folder(folder)

    # Propagate every page deletion to the Notion mirror — without this a folder
    # delete left N orphaned Notion pages permanently out of sync with the wiki.
    notion_msgs = []
    if delete_file_if_configured is not None:
        for page in pages:
            rel = _rel_path_for(page)
            try:
                msg = await delete_file_if_configured(rel)
                if msg:
                    notion_msgs.append(msg)
            except Exception as e:  # pragma: no cover - network/runtime guard
                log.warning("[notion] folder-delete archive failed for %s: %s", rel, e)

    lines = [
        f"Deleted folder `{folder}/` — {reason.strip()}",
        f"- {len(deleted_paths)} file(s) removed from GitHub",
        f"- {page_count} page(s) removed from in-memory index",
    ]
    if notion_msgs:
        lines.append(f"- Notion: {len(notion_msgs)} page(s) archived")
    engine._rebuild_backlinks()  # edges keyed by folder/stem move with the folder
    return "\n".join(lines)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def rename_folder(old_folder: str, new_folder: str, reason: str = "") -> str:
    """Rename or move a wiki folder by relocating every file inside it.

    Args:
        old_folder: Current folder path (e.g. 'drafts').
        new_folder: Destination folder path (e.g. 'archive/drafts').
        reason:     Optional audit note for Git commit messages.

    All pages keep their filenames; only the folder prefix changes.
    """
    writer, err = _require_writer()
    if err:
        return err

    old_folder = _normalize_folder(old_folder)
    new_folder = _normalize_folder(new_folder)
    for label, path in (("old_folder", old_folder), ("new_folder", new_folder)):
        if msg := _validate_folder_path(path):
            return f"Error: invalid {label} — {msg}"
        if msg := _write_guard_folder(path):
            return f"Error: invalid {label} — {msg}"

    if old_folder == new_folder:
        return "Error: old_folder and new_folder are the same."

    engine = _get_engine()
    pages = _pages_in_folder(engine, old_folder)
    if msg := _write_guard_pages(pages, destructive=True):
        return f"Error: {msg}"
    if not pages and not _local_folder_exists(old_folder):
        return f"Error: source folder not found: {old_folder}"

    try:
        # Atomic rename: one commit moves everything — a mid-loop network
        # failure can never leave the folder split across two locations.
        moved = await writer.rename_wiki_folder_atomic(old_folder, new_folder, reason=reason)
    except GitHubWriteError as e:
        return f"Error: {e}"

    for page in pages:
        _deindex_page_in_engine(engine, page)
        # Prefix replacement, NOT wholesale assignment: a nested page at
        # old/sub/page.md must reindex as new/sub, not flatten to new/ —
        # otherwise in-memory state diverges from the atomically-moved
        # reality on GitHub until the next restart.
        suffix = page.folder[len(old_folder):]
        page.folder = new_folder + suffix
        page.path = WIKI_DIR / page.folder / f"{page.stem}.md"
        _index_page_in_engine(engine, page)

    _rename_local_folder(old_folder, new_folder)

    # Notion mirror propagation per page — same staleness class as single-page
    # renames: old paths orphaned, new paths absent without this.
    notion_count = 0
    if delete_file_if_configured is not None or push_file_if_configured is not None:
        for page in pages:
            suffix = page.folder[len(new_folder):]
            old_rel = f"wiki/{old_folder}{suffix}/{page.stem}.md"
            new_rel = f"wiki/{page.folder}/{page.stem}.md"
            try:
                if delete_file_if_configured is not None:
                    await delete_file_if_configured(old_rel)
                await _maybe_notion_push(new_rel)
                notion_count += 1
            except Exception as e:  # pragma: no cover - network/runtime guard
                log.warning("[notion] folder-rename propagation failed for %s: %s", new_rel, e)

    notion_part = f", {notion_count} Notion mirror entrie(s) updated" if notion_count else ""
    engine._rebuild_backlinks()  # edges keyed by folder/stem move with the folder
    return (
        f"Renamed folder `{old_folder}/` → `{new_folder}/` "
        f"({len(moved)} file(s) moved on GitHub, {len(pages)} page(s) re-indexed{notion_part})"
    )


# --- Page CRUD ---

_IMAGE_MAX_BYTES = int(os.environ.get("IMAGE_MAX_BYTES", str(20 * 1024 * 1024)))
_IMAGE_MAX_REDIRECTS = 3


class UnsafeURLError(ValueError):
    """Raised when an outbound fetch target is not allowed."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            ip = mapped
    return ip.is_global and not ip.is_multicast


async def _resolve_public_ip(host: str, port: int) -> str:
    import asyncio as _asyncio
    import socket as _socket

    try:
        infos = await _asyncio.get_running_loop().getaddrinfo(
            host, port, type=_socket.SOCK_STREAM
        )
    except OSError as e:
        raise UnsafeURLError(f"cannot resolve host '{host}'") from e
    addrs = {info[4][0] for info in infos}
    if not addrs:
        raise UnsafeURLError(f"cannot resolve host '{host}'")
    for a in addrs:
        if not _is_public_ip(ipaddress.ip_address(a.split("%", 1)[0])):
            raise UnsafeURLError(f"host '{host}' resolves to a non-public address")
    return sorted(addrs)[0]


def _host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    return any(host == a or host.endswith("." + a) for a in allowed)


async def _safe_fetch(
    url: str,
    allowed_hosts: tuple[str, ...] | None,
    max_bytes: int = _IMAGE_MAX_BYTES,
    timeout: float = 60,
    return_headers: bool = False,
):
    """GET an https URL pinned to a vetted public IP.

    When allowed_hosts is a tuple the host must match it; None means any host
    is acceptable — the SSRF defense is the public-IP pinning either way (DNS
    is resolved up front, every address must be globally routable, and the
    connection targets the vetted IP directly). Redirects are followed manually
    (each hop re-validated) and the body is capped at max_bytes.
    """
    for _ in range(_IMAGE_MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise UnsafeURLError("only https URLs are allowed")
        if parts.username or parts.password:
            raise UnsafeURLError("credentials in URL are not allowed")
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            raise UnsafeURLError("URL has no host")
        if allowed_hosts is not None and not _host_allowed(host, allowed_hosts):
            raise UnsafeURLError(f"host '{host}' is not in the download allowlist")
        port = parts.port or 443
        if port != 443:
            raise UnsafeURLError("only port 443 is allowed")
        ip = await _resolve_public_ip(host, port)
        ip_netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        target = urlunsplit(("https", ip_netloc, parts.path or "/", parts.query, ""))

        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as c:
                async with c.stream(
                    "GET", target,
                    headers={
                        "Host": host,
                        "User-Agent": "WikiBrain/1.0 (personal knowledge ingestion; +https://github.com/srikrishnadeveloper/JOS-MCP)",
                        "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown;q=0.9,*/*;q=0.5",
                    },
                    extensions={"sni_hostname": host},
                ) as r:
                    if r.is_redirect:
                        location = r.headers.get("location")
                        if not location:
                            raise UnsafeURLError("redirect without Location header")
                        url = urljoin(url, location)
                        continue
                    r.raise_for_status()
                    declared = r.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise UnsafeURLError(f"response exceeds {max_bytes} bytes")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise UnsafeURLError(f"response exceeds {max_bytes} bytes")
                    if return_headers:
                        return bytes(buf), r.headers
                    return bytes(buf)
        except UnsafeURLError:
            raise
        except httpx.HTTPStatusError as e:
            # httpx exceptions embed the full request URL, including signed query
            # credentials. The status CODE is safe to surface — it carries no
            # credentials and is the difference between "fixable" (404, 403
            # bot-blocked) and opaque failure.
            raise UnsafeURLError(f"download failed: HTTP {e.response.status_code}") from e
        except httpx.HTTPError as e:
            raise UnsafeURLError(f"download failed: {type(e).__name__}") from e
    raise UnsafeURLError("too many redirects")


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def ingest_url(url: str, folder: str = "sources", name: str = "", title: str = "", max_chars: int = 40000) -> str:
    """Fetch a web page and file it into the wiki as a cited source page.

    Args:
        url:    https URL to fetch (public internet only — the fetch is pinned
                to a vetted public IP; private/loopback addresses are refused).
        folder: wiki folder for the new page (default 'sources').
        name:   kebab-case page stem; derived from the page title when empty.
        title:  page title; extracted from the HTML <title> when empty.
        max_chars: cap on stored markdown length (default 40000).

    HTML is converted to markdown; plain text/markdown is stored as-is. The
    source URL and fetch date are recorded for traceability.
    Reference-inspired: the official fetch reference server retrieves URL
    content — this closes the loop by filing it into the knowledge base.
    """
    if get_writer is None:
        return "Error: write tools not available (writer module missing)."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    url = (url or "").strip()
    if not url:
        return "Error: url is required."
    if not url.startswith("https://"):
        return "Error: only https URLs can be ingested."

    folder = folder.strip().strip("/") or "sources"
    err = _validate_folder_path(folder)
    if err:
        return f"Error: {err}"

    try:
        raw, headers = await _safe_fetch(url, None, max_bytes=4 * 1024 * 1024, timeout=45, return_headers=True)
    except UnsafeURLError as e:
        return f"Error: {e}"

    ctype = (headers.get("content-type") or "").lower()
    charset = "utf-8"
    if "charset=" in ctype:
        charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
    try:
        text = raw.decode(charset, errors="replace")
    except (LookupError, ValueError):
        text = raw.decode("utf-8", errors="replace")

    page_title = title.strip()
    if "html" in ctype or (not ctype and text.lstrip()[:15].lower().startswith(("<!doctype", "<html"))):
        import html2text as _h2t
        if not page_title:
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
            if m:
                page_title = re.sub(r"\s+", " ", m.group(1)).strip()[:120]
        try:
            import trafilatura as _traf
            markdown = _traf.extract(text, output_format="markdown", include_links=True) or ""
        except Exception:
            markdown = ""
        if len(markdown.strip()) < 200:
            # extraction confidence too low (or trafilatura missing) — fall back
            # to full-fidelity conversion rather than storing a hollow page
            conv = _h2t.HTML2Text()
            conv.ignore_images = True
            conv.body_width = 0
            markdown = conv.handle(text)
    elif "pdf" in ctype or (raw[:5] == b"%PDF-"):
        try:
            import io as _io
            from pypdf import PdfReader as _PdfReader
            reader = _PdfReader(_io.BytesIO(raw))
            if len(reader.pages) > 200:
                return f"Error: PDF has {len(reader.pages)} pages — too large to ingest in one page (max 200). Split it or ingest sections."
            parts = []
            for i, pg in enumerate(reader.pages):
                try:
                    parts.append(pg.extract_text() or "")
                except Exception:
                    parts.append("")
            markdown = "\n\n".join(p for p in parts).strip()
            if not page_title:
                try:
                    meta = reader.metadata
                    if meta and meta.title:
                        page_title = str(meta.title).strip()[:120]
                except Exception:
                    pass
            if not markdown:
                return "Error: the PDF yielded no extractable text — it may be scanned images (OCR is not supported)."
        except Exception as e:
            return f"Error: could not parse the PDF ({type(e).__name__})."
    elif "text" in ctype or "markdown" in ctype or not ctype:
        markdown = text
    else:
        return f"Error: unsupported content-type `{ctype.split(';')[0]}` — HTML, text and PDF can be ingested."

    if not page_title:
        m = re.search(r"^#\s+(.+)$", markdown, re.MULTILINE)
        page_title = (m.group(1).strip()[:120] if m else (urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").title() or urlsplit(url).netloc))

    stem = name.strip().strip("/").removesuffix(".md")
    if not stem:
        stem = re.sub(r"[^a-z0-9]+", "-", page_title.lower()).strip("-")[:60] or "ingested-page"
    err = _validate_page_name(stem)
    if err:
        return f"Error: derived page name `{stem}` is invalid ({err}) — pass an explicit name."

    markdown = markdown.strip()
    if len(markdown) > max_chars:
        # cut at the last paragraph boundary within budget so ingested pages
        # don't end mid-word/mid-sentence; fall back to a hard cut when the
        # source has no paragraph structure inside the window
        cut = markdown.rfind("\n\n", 0, max_chars)
        if cut < max_chars // 2:
            cut = max_chars
        markdown = markdown[:cut].rstrip() + "\n\n*[truncated at ingestion — see the source URL for the full text]*"
    if not markdown:
        return "Error: the page contained no extractable content."

    engine = _get_engine()
    if engine.get_page(f"{folder}/{stem}") or engine.get_page(stem):
        return f"Error: `{folder}/{stem}` already exists — use update_page/edit_lines to amend it, or choose another name."

    from datetime import date as _date
    body = f"> Source: <{url}> — ingested {_date.today().isoformat()}\n\n" + markdown
    tags = ["ingested", "source"]

    try:
        result = await writer.create_wiki_page(
            folder=folder,
            name=stem,
            content=body,
            title=page_title,
            tags=tags,
        )
    except GitHubWriteError as e:
        return f"Error: {e}"

    from writer import _build_page, extract_page_meta
    pmeta = extract_page_meta(body)
    full_content = _build_page(body, page_title, tags)
    _write_local_copy(folder, stem, full_content)
    new_path = WIKI_DIR / folder / f"{stem}.md"
    all_tags = list(dict.fromkeys(tags + pmeta.get("hashtag_tags", [])))[:12]
    page = WikiPage(
        path=new_path,
        stem=stem,
        folder=folder,
        title=page_title,
        aliases=[],
        tags=all_tags,
        content=full_content,
        body=body,
        size=len(full_content),
        frontmatter={
            "title": page_title,
            "tags": all_tags,
            "word_count": str(pmeta["word_count"]),
            "char_count": str(pmeta["char_count"]),
            "heading_count": str(pmeta["heading_count"]),
        },
        wikilinks=pmeta["wikilinks"],
    )
    _index_page_in_engine(engine, page)

    commit_url = result.get("commit", {}).get("html_url", "") if isinstance(result, dict) else ""
    # Orphan prevention: an unlinked source page is invisible to the wiki's
    # graph — name the topically-closest existing pages so the agent can wire
    # it in with one edit_lines call.
    related: list[str] = []
    try:
        seen: set[str] = set()
        for hit in engine.search(page_title, limit=6):
            key = hit.get("page", "")
            if key and key != engine.key_for(folder, stem) and key not in seen:
                seen.add(key)
                related.append(key)
            if len(related) >= 3:
                break
    except Exception:
        pass
    link_hint = ""
    if related:
        link_hint = "\nRelated pages to link from: " + ", ".join(f"`{r}`" for r in related) + " — an ingested page with no inbound links is orphaned."
    return f"Ingested `wiki/{folder}/{stem}.md` — **{page_title}** ({len(markdown)} chars).\n{commit_url}{link_hint}".strip()


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def create_page(
    folder: str,
    name: str,
    content: str,
    title: str = "",
    tags: list[str] | None = None,
) -> str:
    """Create a new wiki page. Commits to GitHub and updates the in-memory index.

    The parent folder is created automatically if it does not exist.
    For an empty folder with no pages yet, use create_folder first (optional).

    Args:
        folder:  Target folder path (e.g. 'people', 'topics', 'work/notes').
        name:    kebab-case file stem (no .md extension), e.g. 'new-friend'.
        content: Markdown body (without frontmatter).
        title:   Optional frontmatter title (defaults to prettified name).
        tags:    Optional frontmatter tags.

    Returns a confirmation string with the commit URL.
    """
    writer, err = _require_writer()
    if err:
        return err

    name = _normalize_page_name(name)
    folder = _normalize_folder(folder)
    if not name:
        return "Error: name is required."
    if not content or not content.strip():
        return "Error: content is empty — a page with no body carries no knowledge."
    if msg := _validate_page_name(name):
        return f"Error: {msg}"
    if msg := _validate_folder_path(folder):
        return f"Error: {msg}"
    if msg := _write_guard_folder(folder):
        return f"Error: {msg}"

    try:
        result = await writer.create_wiki_page(
            folder=folder,
            name=name,
            content=content,
            title=title or None,
            tags=tags or None,
        )
    except GitHubWriteError as e:
        return f"Error: {e}"

    # Update in-memory engine so subsequent reads in this session see it.
    engine = _get_engine()
    new_path = WIKI_DIR / folder / f"{name}.md"

    # Extract metadata from body for immediate in-memory use
    from writer import _build_page, extract_page_meta
    pmeta = extract_page_meta(content)
    final_title = title or name.replace("-", " ").title()
    all_tags: list[str] = list(tags or []) + pmeta.get("hashtag_tags", [])
    all_tags = list(dict.fromkeys(all_tags))[:12]

    full_content = _build_page(content, title or None, all_tags or None)
    _write_local_copy(folder, name, full_content)

    page = WikiPage(
        path=new_path,
        stem=name,
        folder=folder,
        title=final_title,
        aliases=[],
        tags=all_tags,
        content=full_content,
        body=content,
        size=len(full_content),
        frontmatter={
            "title": final_title,
            "tags": all_tags,
            "word_count": str(pmeta["word_count"]),
            "char_count": str(pmeta["char_count"]),
            "heading_count": str(pmeta["heading_count"]),
        },
        wikilinks=pmeta["wikilinks"],
    )
    _index_page_in_engine(engine, page)

    commit_url = result.get("commit", {}).get("html_url", "")
    rel_path = f"wiki/{folder}/{name}.md"
    notion_note = await _maybe_notion_push(rel_path)
    link_warning = _broken_links_warning(engine, full_content, engine.key_for(folder, name))
    return f"Created {rel_path}\n{commit_url}{notion_note}{link_warning}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def update_page(name: str, content: str, reason: str = "") -> str:
    """Replace the entire content of an existing page.

    Args:
        name:    page stem or alias (e.g. 'profile').
        content: new full markdown content.
        reason:  short reason for the edit (included in commit message).
    """
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page):
        return f"Error: {msg}"
    if not content or not content.strip():
        return "Error: empty content would wipe the page — use delete_page if removal is intended."
    shrink_note = ""
    if page.size > 2000 and len(content.strip()) < len(page.body) * 0.1:
        shrink_note = (
            f" — WARNING: content shrank from {len(page.body)} to {len(content.strip())} chars "
            f"(>{90}% reduction). If this was unintentional, the previous version is in git history."
        )

    rel_path = _rel_path_for(page)
    try:
        result = await writer.update_wiki_page(rel_path, content, reason=reason)
    except GitHubWriteError as e:
        if "not found" in str(e).lower():
            # Already deleted on GitHub, prune locally
            _deindex_page_in_engine(engine, page)
            _delete_local_copy(page.folder, page.stem)
            return f"Error: Page was not found on GitHub (it may have been deleted externally). Cleaned up local index."
        return f"Error: {e}"

    # Re-read the authoritative GitHub copy: writer.update_wiki_page preserves
    # frontmatter and may transform the submitted body before committing it.
    # The payload just written is the synchronous truth — GitHub's contents API
    # is eventually consistent for seconds after a push, and re-reading once baked
    # pre-write content into memory (the write-roundtrip flake root-caused).
    # Re-read only as a fallback for paths that carry no payload (dedup no-ops).
    written = result.get("written_content")
    if written is not None:
        refreshed = (written, None)
    else:
        try:
            refreshed = await writer.get_file(rel_path)
        except Exception as exc:
            log.warning("[sync] failed to re-read written page %s: %s", rel_path, exc)
            refreshed = None
    full_content = refreshed[0] if refreshed else content
    _refresh_page_in_engine(engine, page, full_content)

    # Local sync
    _write_local_copy(page.folder, page.stem, full_content)

    commit_url = result.get("commit", {}).get("html_url", "")
    notion_note = await _maybe_notion_push(rel_path)
    link_warning = _broken_links_warning(engine, full_content, engine.key_for(page.folder, page.stem))
    return f"Updated {rel_path}\n{commit_url}{notion_note}{link_warning}{shrink_note}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def update_page_meta(name: str, add_tags: list[str] | None = None, remove_tags: list[str] | None = None,
                           add_aliases: list[str] | None = None, remove_aliases: list[str] | None = None,
                           title: str = "", reason: str = "") -> str:
    """Add or remove tags/aliases in a page's frontmatter without touching the body.

    The metadata-curation write: tagging sweeps and alias authoring (aliases
    rank in search as curated synonyms) should never require a full-body
    update_page rewrite — wholesale replacement risks the body for a
    one-line metadata change.

    Args:
        name:          page stem, title, or alias.
        add_tags:      tags to add (deduplicated, existing preserved).
        remove_tags:   tags to remove (absent ones ignored).
        add_aliases:   aliases to add.
        remove_aliases: aliases to remove.
        title:         replace the frontmatter title (the display name search
                       results lead with) — the one scalar metadata field;
                       born-wrong or dated titles otherwise need raw frontmatter
                       edits through edit_lines.
        reason:        short reason for the commit message.
    """
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"
    if not any([add_tags, remove_tags, add_aliases, remove_aliases, title.strip()]):
        return "Error: nothing to change — pass add_tags/remove_tags/add_aliases/remove_aliases/title."

    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page):
        return f"Error: {msg}"

    import yaml as _yaml
    # Memory-first: the session's own writes are the synchronous truth — GitHub
    # contents reads lag seconds behind and would silently drop them here.
    content = page.content
    m = re.match(r"^---\n(.*?)\n---\n", content, re.S)
    if not m:
        return f"Error: `{name}` has no frontmatter block — use update_page to add one first."
    try:
        fm = _yaml.safe_load(m.group(1)) or {}
    except _yaml.YAMLError as e:
        return f"Error: frontmatter is not parseable YAML ({e}) — repair with update_page first."
    if not isinstance(fm, dict):
        return "Error: frontmatter is not a mapping — repair with update_page first."

    def _list(key):
        val = fm.get(key, [])
        if isinstance(val, str):
            val = [val]
        return list(val) if isinstance(val, list) else []

    changed = []
    for key, adds, removes in (("tags", add_tags, remove_tags), ("aliases", add_aliases, remove_aliases)):
        cur = _list(key)
        before = list(cur)
        for item in (adds or []):
            item = str(item).strip()
            if item and item not in cur:
                cur.append(item)
        if removes:
            drop = {str(x).strip().lower() for x in removes}
            cur = [x for x in cur if str(x).lower() not in drop]
        if cur != before:
            fm[key] = cur
            changed.append(f"{key}: {before} → {cur}")

    if title.strip():
        new_title = title.strip()
        if len(new_title) > 200:
            return "Error: title too long (200 chars max)."
        old_title = str(fm.get("title", ""))
        if new_title != old_title:
            fm["title"] = new_title
            changed.append(f"title: {old_title!r} → {new_title!r}")

    if not changed:
        return f"No change — `{name}` already has the requested metadata."

    # The vault-convention updated field moves with any write; body metrics do
    # not (the body is untouched here).
    from datetime import date as _date
    fm["updated"] = _date.today().isoformat()

    fm_text = _yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).rstrip()
    new_content = "---\n" + fm_text + "\n---\n" + content[m.end():]

    rel_path = _rel_path_for(page)
    # update_wiki_page cannot be used here: it is body-oriented BY DESIGN — it
    # strips the caller's frontmatter and rebuilds it from the stored document,
    # which discards the very metadata changes this tool exists to make (caught
    # by the wire probe: tags silently dropped on every call). Write the full
    # document through put_file directly; the write-size/markup guards don't
    # apply since only frontmatter lines changed.
    try:
        existing = await writer.get_file(rel_path)
        if existing is None:
            return f"Error: page not found on GitHub: {rel_path}"
        sha = existing[1]
        msg = f"chatgpt: meta {rel_path}"
        if reason:
            msg += f" — {reason[:100]}"
        result = await writer.put_file(rel_path, new_content, msg, sha=sha)
    except GitHubWriteError as e:
        return f"Error: {e}"

    # The payload just written is the synchronous truth — re-reading GitHub
    # within seconds can return pre-write content (eventual consistency).
    written = result.get("written_content")
    if written is not None:
        full_content = written
    else:
        try:
            refreshed = await writer.get_file(rel_path)
            full_content = refreshed[0] if refreshed else new_content
        except Exception:
            full_content = new_content
    _refresh_page_in_engine(engine, page, full_content)
    _write_local_copy(page.folder, page.stem, full_content)

    commit_url = result.get("commit", {}).get("html_url", "")
    return f"Metadata updated on {rel_path} — " + "; ".join(changed) + f"\n{commit_url}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def append_to_page(name: str, content: str, heading: str = "") -> str:
    """Append content to an existing page, optionally under a heading.

    Args:
        name:    page stem or alias.
        content: text/markdown to append.
        heading: optional heading text (case-insensitive, no leading '#').
                 If found, content is inserted at the end of that section.
                 If not found, a new `## heading` section is created at the end.
                 If empty, content is appended at the very end.
    """
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page):
        return f"Error: {msg}"

    rel_path = _rel_path_for(page)
    try:
        result = await writer.append_to_wiki_page(rel_path, content, heading=heading or None)
    except GitHubWriteError as e:
        return f"Error: {e}"

    # Re-read the authoritative GitHub copy. The Contents API response does not
    # reliably include the updated base64 file body, and frontmatter must not be
    # mistaken for markdown body when refreshing search indexes.
    # The payload just written is the synchronous truth — GitHub's contents API
    # is eventually consistent for seconds after a push, and re-reading once baked
    # pre-write content into memory (the write-roundtrip flake root-caused).
    # Re-read only as a fallback for paths that carry no payload (dedup no-ops).
    written = result.get("written_content")
    if written is not None:
        refreshed = (written, None)
    else:
        try:
            refreshed = await writer.get_file(rel_path)
        except Exception as exc:
            log.warning("[sync] failed to re-read written page %s: %s", rel_path, exc)
            refreshed = None
    if refreshed:
        full_content, _ = refreshed
        _refresh_page_in_engine(engine, page, full_content)
        _write_local_copy(page.folder, page.stem, full_content)

    commit_url = result.get("commit", {}).get("html_url", "")
    target = f"under '{heading}'" if heading else "at end"
    notion_note = await _maybe_notion_push(rel_path)
    # scan the introduced fragment — pre-existing broken links are wiki_health's job
    link_warning = _broken_links_warning(engine, content)
    return f"Appended to {rel_path} ({target})\n{commit_url}{notion_note}{link_warning}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def remove_lines(name: str, block: str) -> str:
    """Remove an exact block of lines from a page — the granular inverse of append_to_page.

    Use to delete a stale bullet, an outdated note, or a superseded section
    fragment WITHOUT reading and rewriting the whole page. The block must
    match verbatim (line-exact). Fails closed with no changes when absent,
    and refuses ambiguity when the block appears multiple times — include
    surrounding lines to disambiguate.

    Args:
        name:  page stem or alias.
        block: the exact lines to remove, verbatim.
    """
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"
    if not block or not block.strip():
        return "Error: empty block — nothing to remove."
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page):
        return f"Error: {msg}"
    rel_path = _rel_path_for(page)
    try:
        result = await writer.remove_from_wiki_page(rel_path, block)
    except GitHubWriteError as e:
        return f"Error: {e}"
    # The payload just written is the synchronous truth — GitHub's contents API
    # is eventually consistent for seconds after a push, and re-reading once baked
    # pre-write content into memory (the write-roundtrip flake root-caused).
    # Re-read only as a fallback for paths that carry no payload (dedup no-ops).
    written = result.get("written_content")
    if written is not None:
        refreshed = (written, None)
    else:
        try:
            refreshed = await writer.get_file(rel_path)
        except Exception as exc:
            log.warning("[sync] failed to re-read written page %s: %s", rel_path, exc)
            refreshed = None
    if refreshed:
        full_content, _ = refreshed
        _refresh_page_in_engine(engine, page, full_content)
        _write_local_copy(page.folder, page.stem, full_content)
    commit_url = result.get("commit", {}).get("html_url", "")
    notion_note = await _maybe_notion_push(rel_path)
    return f"Removed {len(block.strip().splitlines())} line(s) from {rel_path}\n{commit_url}{notion_note}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def replace_section(name: str, heading: str, content: str) -> str:
    """Replace the body of ONE section in a page — targeted editing without full-page rewrite.

    update_page requires resubmitting the entire page: token-expensive for the
    client and one bad generation away from destroying everything outside the
    intended edit. replace_section touches only the named section; the rest of
    the page is byte-identical. Fails closed when the heading doesn't exist,
    listing the available ones — never silently creates or mistargets.

    Args:
        name:    page stem or alias.
        heading: section heading text (case-insensitive, no leading '#').
        content: replacement body for that section.
    """
    if not content or not content.strip():
        return "Error: empty content would hollow out the section — if removal is intended, say so explicitly."
    if not heading or not heading.strip():
        return "Error: heading is required."
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page):
        return f"Error: {msg}"
    rel_path = _rel_path_for(page)
    try:
        result = await writer.replace_section_in_wiki_page(rel_path, heading.strip(), content)
    except GitHubWriteError as e:
        return f"Error: {e}"
    # The payload just written is the synchronous truth — GitHub's contents API
    # is eventually consistent for seconds after a push, and re-reading once baked
    # pre-write content into memory (the write-roundtrip flake root-caused).
    # Re-read only as a fallback for paths that carry no payload (dedup no-ops).
    written = result.get("written_content")
    if written is not None:
        refreshed = (written, None)
    else:
        try:
            refreshed = await writer.get_file(rel_path)
        except Exception as exc:
            log.warning("[sync] failed to re-read written page %s: %s", rel_path, exc)
            refreshed = None
    if refreshed:
        full_content, _ = refreshed
        _refresh_page_in_engine(engine, page, full_content)
        _write_local_copy(page.folder, page.stem, full_content)
    commit_url = result.get("commit", {}).get("html_url", "")
    notion_note = await _maybe_notion_push(rel_path)
    link_warning = _broken_links_warning(engine, content)
    return f"Replaced section '{heading}' in {rel_path}\n{commit_url}{notion_note}{link_warning}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def edit_lines(name: str, block: str, replacement: str) -> str:
    """Replace an exact block of lines with new content, in place.

    The granular edit verb — use it for changing a table row, fixing one stale
    sentence, or updating a list item WITHOUT rewriting the whole page. The
    block must match verbatim (line-exact). Fails closed with no changes when
    absent; refuses ambiguity when the block appears multiple times — include
    surrounding lines to disambiguate. Prefer this over update_page for small
    edits: full replacement risks losing content you haven't read.

    Args:
        name:        page stem or alias.
        block:       the exact lines to replace, verbatim.
        replacement: the new lines to put in their place.
    """
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"
    if not block or not block.strip():
        return "Error: empty block — nothing to edit."
    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    rel_path = _rel_path_for(page)
    try:
        result = await writer.edit_in_wiki_page(rel_path, block, replacement)
    except GitHubWriteError as e:
        return f"Error: {e}"
    written = result.get("written_content")
    if written is not None:
        refreshed = (written, None)
    else:
        try:
            refreshed = await writer.get_file(rel_path)
        except Exception:
            refreshed = None
    if refreshed:
        full_content, _ = refreshed
        _refresh_page_in_engine(engine, page, full_content)
        _write_local_copy(page.folder, page.stem, full_content)
    commit_url = result.get("commit", {}).get("html_url", "")
    return f"Edited {len(block.strip().splitlines())} line(s) in {rel_path}" + "\n" + commit_url


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def write_pages(ops: list[dict], reason: str = "") -> str:
    """Create, update, or delete multiple pages in ONE atomic commit.

    Use for ingests and reorganizations that touch several pages — all-or-
    nothing, no half-applied states, one commit instead of many. Preconditions
    are validated before anything mutates: a failed batch leaves zero residue.

    Args:
        ops:    list of operations, each {"path": "folder/name" or "folder/name.md",
                "action": "create"|"update"|"delete", "content": "markdown"} —
                content required for create/update, ignored for delete. Max 20.
        reason: short reason included in the commit message.
    """
    if get_writer is None:
        return "Error: write tools not available."
    if not ops or not isinstance(ops, list):
        return "Error: ops must be a non-empty list of operations."
    if len(ops) > 20:
        return f"Error: at most 20 operations per call (got {len(ops)})."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    # normalize + validate through the same guards as single-page writes
    normalized = []
    for op in ops:
        action = op.get("action", "")
        raw_path = str(op.get("path", "")).strip().removesuffix(".md").strip("/")
        if not raw_path:
            return "Error: every op needs a path like 'folder/name'."
        if "/" in raw_path:
            folder, _, stem = raw_path.rpartition("/")
        else:
            folder, stem = "root", raw_path
        folder = _normalize_folder(folder)
        stem = _normalize_page_name(stem)
        if msg := _validate_page_name(stem):
            return f"Error in op {raw_path}: {msg}"
        if msg := _validate_folder_path(folder):
            return f"Error in op {raw_path}: {msg}"
        rel = f"wiki/{folder}/{stem}.md" if folder != "root" else f"wiki/{stem}.md"
        entry = {"path": rel, "action": action}
        if action in ("create", "update"):
            content = str(op.get("content", ""))
            if not content.strip():
                return f"Error: {action} requires non-empty content ({rel})."
            entry["content"] = content
        normalized.append(entry)

    try:
        result = await writer.write_pages_atomic(normalized, message=f"chatgpt: batch write — {reason[:150]}" if reason else "chatgpt: batch wiki write")
    except GitHubWriteError as e:
        return f"Error: {e}"

    # Refresh memory + local copies from the batch ops themselves — the
    # payload written IS the truth (eventually-consistent re-reads bake
    # staleness; filesystem scans find nothing since batch writes never
    # touch local files). Without this, batch writes were INVISIBLE
    # in-session until restart — caught by the wire round-trip test.
    engine = _get_engine()
    for entry in normalized:
        rel = entry["path"]  # wiki/folder/name.md
        parts = rel[len("wiki/"):].rsplit("/", 1)
        folder = parts[0] if len(parts) == 2 else ""
        stem = parts[-1][:-3] if parts[-1].endswith(".md") else parts[-1]
        if entry["action"] == "delete":
            key = engine.key_for(folder, stem)
            engine.pages.pop(key, None)
            local = WIKI_DIR / rel[len("wiki/"):]
            try:
                local.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            written = (result.get("written_contents") or {}).get(entry["path"])
            try:
                key = engine.key_for(folder, stem)
                page = engine.pages.get(key)
                if page is None:
                    page = WikiPage(
                        path=WIKI_DIR / folder / f"{stem}.md" if folder else WIKI_DIR / f"{stem}.md",
                        stem=stem, folder=folder, title=stem, aliases=[], tags=[],
                        content="", body="", size=0, frontmatter={},
                    )
                    engine.pages[key] = page
                # Prefer the writer's final committed content (frontmatter built
                # or refreshed) — the raw op payload is body-only and memory-first
                # must reflect what was ACTUALLY committed, not what was requested.
                _refresh_page_in_engine(engine, page, written or entry["content"])
            except Exception:
                log.exception("[sync] batch refresh failed for %s", rel)
            try:
                local = WIKI_DIR / rel[len("wiki/"):]
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_text(written or entry["content"], encoding="utf-8")
            except OSError:
                pass

    engine._rebuild_backlinks()  # pure-delete batches otherwise leave phantom edges
    # Notion mirror propagation — same staleness class as single writes:
    # a batch that never reaches Notion silently desyncs the mirror.
    notion_note = ""
    if delete_file_if_configured is not None or push_file_if_configured is not None:
        notes = []
        for entry in normalized:
            rel = entry["path"]
            try:
                if entry["action"] == "delete":
                    if delete_file_if_configured is not None:
                        await delete_file_if_configured(rel)
                else:
                    note = await _maybe_notion_push(rel)
                    if note:
                        notes.append(note)
            except Exception:
                log.exception("[notion] batch propagation failed for %s", rel)
        if notes:
            notion_note = "\n" + "; ".join(sorted(set(notes)))

    commit_url = result.get("commit", {}).get("html_url", "")
    return f"Batch write applied: {result.get('operations', len(ops))} operation(s) in one atomic commit.\n{commit_url}{notion_note}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def delete_page(name: str, reason: str, force: bool = False) -> str:
    """Delete a wiki page. A reason is required for the audit log.

    Args:
        name:   page stem or alias.
        reason: why the page is being deleted (required).
        force:  delete even when other pages link here (their links will break).
    """
    if not reason or not reason.strip():
        return "Error: reason is required for delete operations."
    if get_writer is None:
        return "Error: write tools not available."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"
    if msg := _write_guard_page(page, destructive=True):
        return f"Error: {msg}"

    page_key = engine.key_for(page.folder, page.stem)
    linker_keys = sorted(engine.backlinks.get(page_key, set()))
    if linker_keys and not force:
        visible = [k for k in linker_keys if (lp := engine.pages.get(k)) is not None and not sanitize.is_private(lp)]
        hidden = len(linker_keys) - len(visible)
        hint = ", ".join(f"`{k}`" for k in visible[:10])
        if len(visible) > 10:
            hint += f" and {len(visible) - 10} more"
        if hidden:
            hint += f" (+{hidden} private)"
        return (
            f"Error: {len(linker_keys)} page(s) link here — deleting breaks those links: {hint}. "
            "Update or remove the links first, or retry with force=True."
        )

    rel_path = _rel_path_for(page)
    try:
        await writer.delete_wiki_page(rel_path, reason=reason)
    except GitHubWriteError as e:
        return f"Error: {e}"

    _deindex_page_in_engine(engine, page)
    engine._rebuild_backlinks()  # phantom edges to the deleted key otherwise linger
    _delete_local_copy(page.folder, page.stem)

    notion_note = ""
    if delete_file_if_configured is not None:
        try:
            msg = await delete_file_if_configured(rel_path)
            if msg:
                notion_note = f"\nNotion: {msg}"
        except Exception as e:  # pragma: no cover - network/runtime guard
            log.warning("[notion] delete archive failed for %s: %s", rel_path, e)
            notion_note = f"\nNotion: archive skipped ({e})"

    broken_note = ""
    if linker_keys:
        broken_note = f" — WARNING: {len(linker_keys)} inbound link(s) now broken"
    return f"Deleted {rel_path} — {reason}{broken_note}{notion_note}"


# ---------------------------------------------------------------------------
# Local disk mirror — keeps wiki/ in sync during dev (Render FS is ephemeral)
# ---------------------------------------------------------------------------


def _absorb_self_write() -> None:
    """Rebaseline the mtime snapshot after a server-initiated disk write.

    Without this the auto-reload scan treats the server's own write as an
    external change and REPLACES the engine mid-write-sequence — memory
    updates already applied to the old instance are silently discarded
    (observed live: renamed pages vanishing from memory right after a
    successful rename). Write+absorb is synchronous, so no read can
    interleave inside it."""
    global _mtime_snapshot
    try:
        snap = _wiki_mtime_snapshot()
        if snap is not None:
            _mtime_snapshot = snap
    except OSError:
        pass

def _write_local_copy(folder: str, name: str, content: str) -> None:
    """Mirror a GitHub write to the local wiki/ tree (best-effort, non-fatal)."""
    try:
        local_path = _local_page_path(folder, name)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(content, encoding="utf-8")
        _absorb_self_write()
        # Sync memory mtime to the write — otherwise every scan sees a mismatch
        # and wastefully deindex+reindexes every just-written page (the content
        # is identical; pure churn). Safe ordering: memory content was already
        # refreshed before this write, so no staleness window opens.
        try:
            engine = _get_engine()
            key = engine.key_for(folder if folder else "root", name)
            page = engine.pages.get(key)
            if page is not None:
                page.mtime = local_path.stat().st_mtime
        except Exception:
            pass
    except Exception as exc:
        log.warning("[local-sync] failed to write %s/%s.md: %s", folder, name, exc)


def _delete_local_copy(folder: str, name: str) -> None:
    """Remove a local wiki page file."""
    try:
        local_path = _local_page_path(folder, name)
        if local_path.exists():
            local_path.unlink()
            _absorb_self_write()
    except Exception as exc:
        log.warning("[local-sync] failed to delete %s/%s.md: %s", folder, name, exc)


def _git_pull() -> str:
    """Run `git pull` in the repo root. Returns output."""
    repo_root = WIKI_DIR.parent  # wiki is at <repo>/wiki
    try:
        result = subprocess.run(
            ["git", "pull", "--ff-only", "origin", os.environ.get("GITHUB_BRANCH", "main").strip() or "main"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (result.stdout + result.stderr).strip()
        if result.returncode != 0:
            return f"git pull failed (rc={result.returncode}): {out}"
        return out
    except FileNotFoundError:
        return "git not found on PATH"
    except subprocess.TimeoutExpired:
        return "git pull timed out (30s)"
    except Exception as exc:
        return f"git pull error: {exc}"


# --- Rename / Move ---

def _rewrite_inbound_links(content: str, targets: set[str], new_stem: str) -> tuple[str, int]:
    """Rewrite wikilinks whose target resolves to the renamed page.

    Link anatomy: [[target]], [[target#section]], [[target|alias]], or both.
    Only the target part is replaced; section and display alias survive.
    Matching is case-insensitive because resolution is. Returns (new_content,
    rewrite_count) — zero rewrites means the caller can skip the file.
    """
    count = 0

    def _sub(m: re.Match) -> str:
        nonlocal count
        inner = m.group(1)
        # split target from optional #section and |alias parts, preserving order
        parts = re.split(r"([#|])", inner, maxsplit=1)
        target = parts[0]
        rest = inner[len(target):]
        if target.strip().lower() in targets:
            count += 1
            return "[[" + new_stem + rest + "]]"
        return m.group(0)

    # fence-aware: a [[wikilink]] inside a fenced code block is literal example
    # text, not a live link — rewriting it corrupts documentation of the very
    # syntax being documented (and diverges from the fence-aware link metrics)
    out = []
    in_fence = False
    fence_marker = ""
    for line in content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            out.append(line)
            continue
        out.append(line if in_fence else _WIKILINK_RE_INNER.sub(_sub, line))
    return "\n".join(out), count


_WIKILINK_RE_INNER = re.compile(r"\[\[([^\]]+?)\]\]")


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def rename_page(
    name: str,
    new_name: str = "",
    new_folder: str = "",
    reason: str = "",
) -> str:
    """Rename a wiki page and/or move it to a different folder.

    This creates the new file, copies the content, deletes the old file,
    and updates the in-memory index — all in one operation.

    Args:
        name:       current page stem or alias.
        new_name:   new file stem (kebab-case, no .md). Empty = keep same name.
        new_folder: destination folder. Empty = keep same folder.
        reason:     short reason for the rename (included in commit message).
    """
    if get_writer is None:
        return "Error: write tools not available."
    if not new_name and not new_folder:
        return "Error: provide new_name, new_folder, or both."
    try:
        writer = get_writer()
    except GitHubWriteError as e:
        return f"Error: {e}"

    engine = _get_engine()
    page = engine.get_page(name)
    if not page:
        return f"Page not found: {name}"

    old_rel = _rel_path_for(page)
    dst_folder = _normalize_folder(new_folder or page.folder)
    dst_name = _normalize_page_name(new_name) or page.stem
    if msg := _validate_page_name(dst_name):
        return f"Error: {msg}"
    if msg := _validate_folder_path(dst_folder):
        return f"Error: {msg}"
    if msg := _write_guard_page(page, destructive=True):
        return f"Error: {msg}"
    if msg := _write_guard_folder(dst_folder):
        return f"Error: {msg}"
    new_rel = f"wiki/{dst_folder}/{dst_name}.md"

    if old_rel == new_rel:
        return "Error: source and destination are the same."

    # Check destination doesn't already exist
    try:
        existing = await writer.get_file(new_rel)
    except GitHubWriteError as e:
        return f"Error checking destination: {e}"
    if existing is not None:
        return f"Error: destination already exists: {new_rel}"

    # Memory-first for source content: what this session wrote IS the
    # synchronous truth; a rename right after a write would otherwise read
    # pre-write content back from the eventually-consistent API.
    if page.content:
        content = page.content
    else:
        try:
            current = await writer.get_file(old_rel)
        except GitHubWriteError as e:
            return f"Error reading source: {e}"
        if current is None:
            return f"Error: source not found on GitHub: {old_rel}"
        content, _old_sha = current

    # Inbound link preservation: every page linking here keeps working.
    # Targets resolving to this page pre-rename: stem, title, aliases — lowercase.
    targets = {page.stem.lower(), str(page.title).lower()}
    targets.update(a.lower() for a in (page.aliases or []) if a)
    targets |= {t.replace(" ", "-") for t in list(targets)} | {t.replace("-", " ") for t in list(targets)}
    targets.discard("")

    old_key = engine.key_for(page.folder, page.stem)
    linker_keys = sorted(engine.backlinks.get(old_key, set()))
    link_rewrites: dict[str, str] = {}
    for key in linker_keys:
        linker = engine.pages.get(key)
        if linker is None:
            continue
        linker_rel = _rel_path_for(linker)
        if linker_rel == old_rel:
            continue  # self-links travel inside the moved content — rewritten below
        # Memory-first: the engine holds what THIS session wrote — the
        # synchronous truth. Re-reading GitHub here loses to eventual
        # consistency when the linker was itself just written (the rename
        # then silently rewrites nothing — caught by the wire round-trip).
        linker_content = linker.content or None
        if linker_content is None:
            try:
                linker_file = await writer.get_file(linker_rel)
            except GitHubWriteError as e:
                return f"Error reading linking page {linker_rel}: {e}"
            if linker_file is None:
                continue
            linker_content = linker_file[0]
        rewritten, n = _rewrite_inbound_links(linker_content, targets, dst_name)
        if n:
            link_rewrites[linker_rel] = rewritten

    # The moved blob is the original content byte-for-byte. Self-referential
    # links (a page linking to itself) would need a content rewrite — vanishingly
    # rare and non-breaking for readers, so deliberately out of scope.
    try:
        await writer.rename_page_with_link_updates(old_rel, new_rel, link_rewrites, reason=reason)
    except GitHubWriteError as e:
        return f"Error: atomic rename failed (nothing was mutated): {e}"

    # Update in-memory state for rewritten linkers
    for rel, rewritten in link_rewrites.items():
        lk = next((k for k, p in engine.pages.items() if _rel_path_for(p) == rel), None)
        if lk:
            lp = engine.pages[lk]
            lp.wikilinks = _extract_wikilinks(rewritten)
            lp.content = rewritten
            fm_l, body_l = WikiEngine._parse_frontmatter(rewritten)
            lp.body = body_l
            lp.body_lower = body_l.casefold()
            _write_local_copy(lp.folder, lp.stem, rewritten)

    _deindex_page_in_engine(engine, page)

    fm, body = WikiEngine._parse_frontmatter(content)
    title = fm.get("title", dst_name.replace("-", " ").title())
    aliases = fm.get("aliases", [])
    if isinstance(aliases, str):
        aliases = [aliases]
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    wikilinks = _extract_wikilinks(body)

    new_page = WikiPage(
        path=WIKI_DIR / dst_folder / f"{dst_name}.md",
        stem=dst_name, folder=dst_folder,
        title=title, aliases=aliases, tags=tags,
        content=content, body=body, size=len(content),
        frontmatter=fm,
        wikilinks=wikilinks,
    )
    _index_page_in_engine(engine, new_page)
    engine._rebuild_backlinks()  # edges move with the rename — stale keys break get_backlinks/delete-protection until restart

    # Local sync
    _write_local_copy(dst_folder, dst_name, content)
    _delete_local_copy(page.folder, page.stem)

    # Notion mirror propagation: without this every rename left the mirror
    # permanently stale — old path orphaned, new path absent. Archive the old
    # path first, then push the new one (order matters if both fail halfway:
    # a missing mirror entry is recoverable, a wrong-path one is confusing).
    notion_note = ""
    if delete_file_if_configured is not None or push_file_if_configured is not None:
        try:
            if delete_file_if_configured is not None:
                msg = await delete_file_if_configured(old_rel)
                if msg:
                    notion_note += f"\nNotion: {msg}"
            notion_note += await _maybe_notion_push(new_rel)
        except Exception as e:  # pragma: no cover - network/runtime guard
            log.warning("[notion] rename propagation failed for %s: %s", new_rel, e)
            notion_note += f"\nNotion: sync skipped ({e})"

    return f"Renamed {old_rel} → {new_rel}{notion_note}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def move_page(name: str, new_folder: str, reason: str = "") -> str:
    """Move a wiki page to a different folder (shortcut for rename_page).

    Args:
        name:       current page stem or alias.
        new_folder: destination folder (e.g. 'personal', 'people').
        reason:     short reason for the move.
    """
    return await rename_page(name=name, new_folder=new_folder, reason=reason)


# --- Admin tools ---

@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def wiki_health_check() -> str:
    """Structural health report for the wiki vault.

    Runs the offline wiki-health scanner: broken wikilinks, malformed or
    duplicate frontmatter, missing titles, empty pages, escaped wikilinks,
    leftover demo markers, and — critically for a personal vault — possible
    committed secrets (API keys, tokens) that should be redacted before
    publishing. Read-only; use it after a batch of writes or before publishing.
    """
    try:
        import wiki_health
        _pages, issues, stats = wiki_health.scan_wiki(WIKI_DIR)
    except Exception as exc:  # scanner failure must not kill the tool
        return f"Wiki health scan failed: {exc}"
    lines = [
        f"Wiki health: {stats['pages']} pages, {stats['links']} wikilinks, "
        f"{stats['errors']} errors, {stats['warnings']} warnings"
    ]
    # Bounded output: cap shown issues explicitly rather than flooding context.
    CAP = 50
    shown = [i for i in issues if i.severity != "info"][:CAP]
    for issue in shown:
        lines.append(f"{issue.severity.upper():7} {issue.path}: {issue.message}")
    non_info = sum(1 for i in issues if i.severity != "info")
    if non_info > CAP:
        lines.append(f"({non_info - CAP} further issues hidden — fix the first batch and re-run)")
    if non_info == 0:
        lines.append("No structural problems found.")
    return sanitize.redact("\n".join(lines))


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def list_folders() -> str:
    """List all wiki folders with page counts."""
    engine = _get_engine()
    folders = _public_folder_counts(engine)
    lines = [f"**{len(folders)} folders** · {sum(folders.values())} visible pages\n"]
    for f, c in sorted(folders.items()):
        lines.append(f"- **{f}/** — {c} pages")
    return "\n".join(lines)


# --- Notion sync tools (optional; require NOTION_TOKEN + NOTION_DATABASE_ID) ---

@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def notion_sync_push(all_pages: bool = True, dry_run: bool = False) -> str:
    """Mirror wiki markdown into Notion (needs NOTION_TOKEN + NOTION_DATABASE_ID).

    create_page / update_page / append_to_page already auto-push the one file
    they touch. Use this to (re)push every page, e.g. for a first full sync.

    Args:
        all_pages: push every wiki file (default True).
        dry_run:   plan only — list what WOULD be created/updated/skipped
                   without mutating anything. Always dry-run a first sync.
    """
    if NotionSync is None:
        return "Error: notion_sync module not available."
    try:
        sync = NotionSync()
        if all_pages:
            lines = await sync.push_all(dry_run=dry_run)
            if not lines:
                return "No wiki files to push."
            header = "DRY RUN — nothing was mutated:\n" if dry_run else ""
            return header + "\n".join(lines)
        return "Error: set all_pages=true, or just create_page (it auto-syncs one file)."
    except NotionSyncError as e:
        return f"Error: {e}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
async def notion_sync_pull(dry_run: bool = False) -> str:
    """Pull edits made in Notion back into the GitHub wiki (needs NOTION_TOKEN + GITHUB_TOKEN).

    Args:
        dry_run: plan only — list what WOULD be pulled/created/conflicted
                 without mutating the wiki. Always dry-run first.
    """
    if NotionSync is None:
        return "Error: notion_sync module not available."
    try:
        sync = NotionSync()
        lines = await sync.pull_all(dry_run=dry_run)
        if not lines:
            return "Nothing to pull."
        header = "DRY RUN — nothing was mutated:\n" if dry_run else ""
        return header + "\n".join(lines)
    except NotionSyncError as e:
        return f"Error: {e}"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def notion_sync_status() -> str:
    """Show Notion sync configuration and how many pages are mapped."""
    if NotionSync is None:
        return "Error: notion_sync module not available."
    sync = NotionSync()
    return json.dumps(sync.status(), indent=2)


# ---------------------------------------------------------------------------
# Entry point — stdio (local) or streamable-http / sse (cloud)
# LEARN: Running "python server.py" directly starts this block.
#        Cursor instead runs the same file but connects via stdin/stdout (stdio).
# ---------------------------------------------------------------------------

def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from a repo-root .env (local dev). No-op on Render."""
    env_path = _REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
    _load_dotenv()

    # Optional: pull latest wiki from git before indexing (local dev only)
    if os.environ.get("WIKI_AUTO_PULL", "").strip() in ("1", "true", "yes"):
        log.info("[auto-pull] pulling latest from GitHub...")
        pull_result = _git_pull()
        log.info("[auto-pull] %s", pull_result)

    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if "--sse" in sys.argv:
        transport = "sse"
    if "--http" in sys.argv:
        transport = "streamable-http"
    # sanitize.py reads MCP_TRANSPORT to decide whether WIKI_DISABLE_REDACTION is allowed.
    os.environ["MCP_TRANSPORT"] = transport
    sanitize._disabled()

    if transport in ("sse", "streamable-http"):
        _install_log_redaction()
        api_key = (os.environ.get("MCP_API_KEY") or "").strip()
        allow_query_token = os.environ.get("MCP_ALLOW_QUERY_TOKEN", "").strip().lower() in _TRUTHY
        if not api_key:
            if os.environ.get("MCP_ALLOW_UNAUTHENTICATED", "").strip().lower() in _TRUTHY:
                mcp_server.settings.host = "127.0.0.1"
                log.warning("[AUTH] MCP_API_KEY not set — MCP_ALLOW_UNAUTHENTICATED=1, binding to 127.0.0.1 only")
            else:
                log.error(
                    "[AUTH] MCP_API_KEY is required for %s transport. Set it (e.g. on Render), "
                    "or set MCP_ALLOW_UNAUTHENTICATED=1 for a localhost-only dev server.",
                    transport,
                )
                sys.exit(1)
        if api_key:
            log.info("[AUTH] API key auth ENABLED — Bearer token required on all /mcp requests")
            if allow_query_token:
                log.warning(
                    "[AUTH] MCP_ALLOW_QUERY_TOKEN=1 — query-string token auth accepted. The key travels "
                    "in URLs; treat connector URLs as secrets and rotate if exposed."
                )
            # Monkey-patch FastMCP app factories to inject auth + abuse controls into uvicorn.
            _orig_http = mcp_server.streamable_http_app
            _orig_sse = mcp_server.sse_app
            try:
                rate_limit = int(os.environ.get("MCP_RATE_LIMIT_PER_MINUTE", "120"))
            except ValueError:
                rate_limit = 120
            try:
                max_body_bytes = int(os.environ.get("MCP_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
            except ValueError:
                max_body_bytes = 2 * 1024 * 1024

            def _secure_app(app):
                secured = APIKeyMiddleware(app, api_key, allow_query_token)
                limited = RateLimitMiddleware(secured, rate_limit)
                return BodyLimitMiddleware(limited, max_body_bytes)

            def _secured_http(*args, **kwargs):
                return _secure_app(_orig_http(*args, **kwargs))

            def _secured_sse(*args, **kwargs):
                return _secure_app(_orig_sse(*args, **kwargs))

            mcp_server.streamable_http_app = _secured_http  # type: ignore[method-assign]
            mcp_server.sse_app = _secured_sse              # type: ignore[method-assign]

    _start_rehydrate_thread()
    mcp_server.run(transport=transport)
