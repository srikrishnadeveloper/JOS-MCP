"""Unit tests for wiki_health.py using temporary markdown fixtures."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import wiki_health

PASS = FAIL = TOTAL = 0


def test(name: str, condition: bool, detail: str = ""):
    global PASS, FAIL, TOTAL
    TOTAL += 1
    if condition:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} -- {detail}")


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def messages(issues):
    return "\n".join(f"{i.severity}:{i.path}:{i.message}" for i in issues)


def main() -> bool:
    print("=" * 60)
    print(" Wiki Health — Unit Tests")
    print("=" * 60)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write(root, "index.md", "---\ntitle: Index\n---\n[[Target]]\n")
        write(root, "target.md", "---\ntitle: Target\naliases: [Destination]\n---\nBody\n")
        pages, issues, stats = wiki_health.scan_wiki(root)
        test("clean fixture scans two pages", stats["pages"] == 2)
        test("clean fixture has no errors", stats["errors"] == 0, messages(issues))
        test("index inbound target is not orphan", not any(i.path == "target.md" and i.severity == "info" for i in issues))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write(root, "broken.md", "---\ntitle: Broken\n---\n[[missing-page]]\n")
        write(root, "bad-yaml.md", "---\ntitle: Bad\nsources: [one, #unquoted]\n---\nBody\n")
        write(root, "double.md", "---\ntitle: One\n---\n---\ntitle: Two\n---\nBody\n")
        write(root, "escaped.md", "---\ntitle: Escaped\n---\n\\[\\[target\\]\]\n")
        write(root, "a/python.md", "---\ntitle: Python A\n---\nBody\n")
        write(root, "b/python.md", "---\ntitle: Python B\n---\nBody\n")
        pages, issues, stats = wiki_health.scan_wiki(root)
        text = messages(issues)
        test("broken wikilink is error", "broken wikilink [[missing-page]]" in text, text)
        test("yaml frontmatter error detected", "frontmatter YAML error" in text, text)
        test("duplicate frontmatter detected", "duplicate adjacent frontmatter" in text, text)
        test("escaped wikilink detected", "escaped wikilinks" in text, text)
        test("ambiguous duplicate stem detected", "ambiguous duplicate page stem 'python'" in text, text)
        test("orphan info generated", stats["infos"] > 0)
        test("multiple errors counted", stats["errors"] >= 3, str(stats))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write(root, "demo.md", "---\ntitle: Demo\n---\nFictional demo content for Alex Dev.\n")
        pages, issues, stats = wiki_health.scan_wiki(root)
        test("demo marker warning", any("demo marker" in i.message for i in issues), messages(issues))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write(root, "changelog.md", "---\ntitle: Changelog\n---\nHistorical note about demo wiki repair.\n")
        pages, issues, stats = wiki_health.scan_wiki(root)
        test("changelog demo history not warning", not any("demo marker" in i.message for i in issues), messages(issues))

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        jwt_value = "eyJhbGciOiJIUzI1NiJ9." + ("payloadvalue" * 2) + "." + ("signaturevalue" * 2)
        secret_body = (
            "AIza" + "A" * 35 + "\n"
            + jwt_value + "\n"
            + "ghp_" + "a" * 30 + "\n"
            + "ntn_" + "n" * 30 + "\n"
        )
        write(root, "secrets.md", "---\ntitle: Secrets\n---\n" + secret_body)
        pages, issues, stats = wiki_health.scan_wiki(root)
        text = messages(issues)
        test("secret-like credentials are errors", stats["errors"] >= 4, text)
        test("google key scan does not leak value", "AIza" + "A" * 35 not in text, text)
        test("github token scan does not leak value", "ghp_" + "a" * 30 not in text, text)

    # overlap_acknowledged: pair-specific suppression, never blanket
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        words = " ".join(f"sharedword{i}" for i in range(80))
        write(root, "ack-a.md", "---\ntitle: A\noverlap_acknowledged: [ack-b]\n---\n" + words + " " + words)
        write(root, "ack-b.md", "---\ntitle: B\n---\n" + words + " extra filler words here")
        write(root, "ack-c.md", "---\ntitle: C\n---\n" + words)
        write(root, "ack-d.md", "---\ntitle: D\n---\n" + words)
        pages, issues, stats = wiki_health.scan_wiki(root)
        dup_warnings = [i for i in issues if "near-duplicate" in i.message]
        pair_ab = any("ack-a" in i.path and "ack-b" in i.message for i in dup_warnings)
        pair_cd = any("ack-c" in i.path and "ack-d" in i.message for i in dup_warnings)
        test("acknowledged overlap suppressed", not pair_ab, messages(dup_warnings))
        test("unacknowledged overlap still warns", pair_cd, messages(dup_warnings))

    # inline-code span awareness: backticked [[links]] are documentation of the
    # syntax, not graph edges (pinned 2026-12-19 — the checker used to flag
    # example syntax as broken links)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "real.md").write_text("# Real\nlinks to [[other]]\n")
        (root / "other.md").write_text("# Other\nshows the syntax: `[[real]]` and a real link back to [[real]]\n")
        (root / "docs.md").write_text("# Docs\nexample `[[nonexistent-example]]` must not error\n")
        pages, issues, _stats = wiki_health.scan_wiki(root)
        broken = [i for i in issues if "broken wikilink" in i.message]
        test("backticked example links are not graph edges", len(broken) == 0, [i.message for i in broken])
        test("real links still validated", not any("nonexistent-example" in i.message for i in issues), "leak")

    # .demo-vault marker gates demo-marker warnings: private vaults still catch
    # leaks, the bundled demo vault is quiet (mutation-verified both directions)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "x.md").write_text("# X\nmentions alex dev\n")
        _p, iss1, _s = wiki_health.scan_wiki(root)
        test("demo markers flagged in private-style vault", any("demo marker" in i.message for i in iss1), "not flagged")
        (root / ".demo-vault").write_text("")
        _p2, iss2, _s2 = wiki_health.scan_wiki(root)
        test("demo vault marker silences the warning", not any("demo marker" in i.message for i in iss2), "still flagged")

    print(f"\n{'=' * 60}")
    print(f" Results: {PASS}/{TOTAL} passed, {FAIL} failed")
    print("=" * 60)
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
