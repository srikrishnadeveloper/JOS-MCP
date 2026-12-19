#!/usr/bin/env python3
"""Offline wiki health checker.

Checks markdown navigation and structural integrity without requiring the MCP
server, GitHub, or Notion. Intended for local maintenance and CI.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

WIKILINK_RE = re.compile(r"\[\[([^\]\|#]+?)(?:\#[^\]\|]+)?(?:\|[^\]]+)?\]\]")
ESCAPED_WIKILINK_RE = re.compile(r"\\\[\\\[.+?\\\]\\\]")
DEMO_MARKERS = ("alex dev", "fictional demo", "demo wiki")
SECRET_PATTERNS = {
    "Google API key": re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    "JWT credential": re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "GitHub token": re.compile(r"(?:ghp|github_pat)_[A-Za-z0-9_]{20,}"),
    "Notion integration token": re.compile(r"ntn_[A-Za-z0-9]{20,}"),
    "Slack token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    "AWS access key": re.compile(r"AKIA[0-9A-Z]{16}"),
}


@dataclass
class Issue:
    severity: str
    path: str
    message: str


@dataclass
class PageInfo:
    path: str
    stem: str
    folder_key: str
    title: str
    aliases: list[str]
    links: list[str]
    body: str
    meta: dict[str, Any] | None = None


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str, str | None, bool]:
    """Return (metadata, body, yaml_error, duplicate_frontmatter)."""
    if not text.startswith("---"):
        return {}, text, None, False

    lines = text.splitlines()
    closing = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            closing = i
            break
    if closing is None:
        return {}, text, "frontmatter opening --- has no closing ---", False

    raw_meta = "\n".join(lines[1:closing])
    body = "\n".join(lines[closing + 1 :]).lstrip("\n")
    duplicate = closing + 1 < len(lines) and lines[closing + 1].strip() == "---"
    try:
        meta = yaml.safe_load(raw_meta) or {}
        if not isinstance(meta, dict):
            return {}, body, "frontmatter YAML is not a mapping", duplicate
        return meta, body, None, duplicate
    except yaml.YAMLError as e:
        return {}, body, f"frontmatter YAML error: {e.__class__.__name__}", duplicate


def _list_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.strip("[]").split(",") if v.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _extract_wikilinks(body: str) -> list[str]:
    """Wikilink targets ignoring fenced code — [[links]] in examples aren't graph edges."""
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
    # Inline code spans are examples, not graph edges — a documentation page
    # must be able to show the `[[link]]` syntax itself without the checker
    # treating it as a real edge (found when documenting anchor syntax 2026-12-19).
    import re as _re
    joined = "\n".join(out_lines)
    joined = _re.sub(r"`[^`\n]*`", lambda m: " " * len(m.group(0)), joined)
    return [m.group(1).strip() for m in WIKILINK_RE.finditer(joined)]


def scan_wiki(root: Path) -> tuple[list[PageInfo], list[Issue], dict[str, int]]:
    root = root.resolve()
    files = sorted(root.rglob("*.md"))
    pages: list[PageInfo] = []
    issues: list[Issue] = []

    for path in files:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, body, yaml_error, duplicate = _split_frontmatter(text)
        folder_key = path.with_suffix("").relative_to(root).as_posix().lower()
        title = str(meta.get("title") or "").strip()
        aliases = _list_strings(meta.get("aliases"))
        links = _extract_wikilinks(body)
        pages.append(
            PageInfo(
                path=rel,
                stem=path.stem.lower(),
                folder_key=folder_key,
                title=title,
                aliases=aliases,
                links=links,
                body=body,
                meta=meta,
            )
        )

        if yaml_error:
            issues.append(Issue("error", rel, yaml_error))
        if duplicate:
            issues.append(Issue("error", rel, "duplicate adjacent frontmatter block"))
        if not title:
            issues.append(Issue("warning", rel, "missing frontmatter title"))
        if not body.strip():
            issues.append(Issue("warning", rel, "empty page body"))
        if ESCAPED_WIKILINK_RE.search(body):
            issues.append(Issue("warning", rel, "contains escaped wikilinks (\\[[...\\]])"))
        for secret_name, secret_pattern in SECRET_PATTERNS.items():
            if secret_pattern.search(text):
                issues.append(Issue("error", rel, f"contains possible {secret_name}; redact it before publishing"))

        lowered = body.lower()
        # Demo-marker warnings exist to catch demo content leaking into a
        # PRIVATE vault — but the bundled demo wiki is supposed to contain them,
        # so every health run on it emitted pure noise. The demo wiki carries a
        # `.demo-vault` marker file that legitimately silences the check.
        demo_vault = (root / ".demo-vault").exists()
        scan_demo_markers = path.name not in {"changelog.md", "log.md"} and not demo_vault
        for marker in DEMO_MARKERS if scan_demo_markers else ():
            if marker in lowered:
                issues.append(Issue("warning", rel, f"contains demo marker {marker!r}"))
                break

    valid_targets: set[str] = set()
    stem_counts: dict[str, int] = {}
    inbound: dict[str, set[str]] = {}
    for page in pages:
        stem_counts[page.stem] = stem_counts.get(page.stem, 0) + 1
        valid_targets.update(
            key for key in {page.stem, page.folder_key, page.title.lower(), *(a.lower() for a in page.aliases)} if key
        )

    for stem, count in sorted(stem_counts.items()):
        if count > 1:
            paths = ", ".join(p.path for p in pages if p.stem == stem)
            issues.append(Issue("warning", paths, f"ambiguous duplicate page stem {stem!r} ({count} pages)"))

    broken = 0
    total_links = 0
    for page in pages:
        for target in page.links:
            total_links += 1
            normalized = target.strip().lower()
            if normalized not in valid_targets:
                broken += 1
                issues.append(Issue("error", page.path, f"broken wikilink [[{target}]]"))
            else:
                inbound.setdefault(normalized, set()).add(page.path)

    special = {"index.md", "changelog.md", "log.md"}
    orphan_count = 0
    linked_pages: set[str] = set()
    for page in pages:
        for target in page.links:
            normalized = target.strip().lower()
            candidates = [
                p for p in pages
                if normalized in {p.stem, p.folder_key, p.title.lower(), *(a.lower() for a in p.aliases)}
            ]
            for candidate in candidates:
                if candidate.path != page.path:
                    linked_pages.add(candidate.path)
    for page in pages:
        if page.path not in special and page.path not in linked_pages:
            orphan_count += 1
            issues.append(Issue("info", page.path, "orphan page (no inbound wikilinks)"))

    # Near-duplicate detection: pages whose significant-word sets overlap
    # heavily usually mean fragmented knowledge that should be merged or at
    # least cross-linked. Months of incremental ingest produce these silently.
    word_sets: dict[str, frozenset] = {}
    for page in pages:
        words = frozenset(
            w for w in re.findall(r"[a-z0-9]+", page.body.lower()) if len(w) >= 4
        )
        if len(words) >= 30:  # tiny pages produce noise, not signal
            word_sets[page.path] = words
    paths = sorted(word_sets)
    near_dupes = 0
    for i in range(len(paths)):
        for j in range(i + 1, len(paths)):
            a, b = word_sets[paths[i]], word_sets[paths[j]]
            union = len(a | b)
            if not union:
                continue
            sim = len(a & b) / union
            if sim >= 0.6:
                # Acknowledgment mechanism: some overlaps are intentional —
                # a chronological archive dump legitimately contains the same
                # prompts as its topical reorganization. Either page may declare
                # `overlap_acknowledged: [other-page]` in frontmatter to document
                # the intent; documented overlap is not a warning.
                by_path = {p.path: p for p in pages}
                pi, pj = by_path.get(paths[i]), by_path.get(paths[j])
                def _acks(page, other_path, other_stem):
                    if not page or not page.meta:
                        return False
                    acks = page.meta.get("overlap_acknowledged") or []
                    if isinstance(acks, str):
                        acks = [acks]
                    ack_norm = {str(a).lower().removesuffix(".md") for a in acks}
                    return other_path.lower().removesuffix(".md") in ack_norm or other_stem.lower() in ack_norm
                stem_i = paths[i].split("/")[-1].removesuffix(".md")
                stem_j = paths[j].split("/")[-1].removesuffix(".md")
                if _acks(pi, paths[j], stem_j) or _acks(pj, paths[i], stem_i):
                    continue
                near_dupes += 1
                issues.append(Issue(
                    "warning", paths[i],
                    f"near-duplicate content ({sim:.0%} word overlap with {paths[j]}) — consider merging or cross-linking",
                ))

    stats = {
        "pages": len(pages),
        "links": total_links,
        "broken_links": broken,
        "orphans": orphan_count,
        "near_duplicates": near_dupes,
        "errors": sum(1 for i in issues if i.severity == "error"),
        "warnings": sum(1 for i in issues if i.severity == "warning"),
        "infos": sum(1 for i in issues if i.severity == "info"),
    }
    return pages, issues, stats


def format_text(root: Path, issues: list[Issue], stats: dict[str, int], *, include_info: bool) -> str:
    lines = [
        f"Wiki health: {stats['pages']} pages, {stats['links']} wikilinks, "
        f"{stats['errors']} errors, {stats['warnings']} warnings, {stats['infos']} infos"
    ]
    for issue in issues:
        if issue.severity == "info" and not include_info:
            continue
        lines.append(f"{issue.severity.upper():7} {issue.path}: {issue.message}")
    if not include_info and stats["infos"]:
        lines.append(f"({stats['infos']} informational orphan findings hidden; use --info to show)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wiki", nargs="?", default="wiki", help="wiki directory (default: wiki)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--info", action="store_true", help="include informational orphan findings")
    parser.add_argument(
        "--fail-on",
        choices=("error", "warning", "never"),
        default="error",
        help="minimum severity that exits nonzero (default: error)",
    )
    args = parser.parse_args(argv)

    root = Path(args.wiki)
    if not root.is_dir():
        print(f"wiki directory not found: {root}", file=sys.stderr)
        return 2

    pages, issues, stats = scan_wiki(root)
    del pages  # currently only needed internally; keep report compact
    if args.json:
        print(json.dumps({"stats": stats, "issues": [asdict(i) for i in issues]}, indent=2))
    else:
        print(format_text(root, issues, stats, include_info=args.info))

    if args.fail_on == "never":
        return 0
    failing = {"error"} if args.fail_on == "error" else {"error", "warning"}
    return 1 if any(i.severity in failing for i in issues) else 0


if __name__ == "__main__":
    raise SystemExit(main())
