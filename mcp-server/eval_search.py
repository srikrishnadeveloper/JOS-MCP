#!/usr/bin/env python3
"""Demo-wiki search-quality evaluation — the regression gate for ranking changes.

The private vault's eval catches real-world failure modes (archive flooding);
this one runs against the shipped demo wiki so search regressions surface in
THIS repo's CI, where engine changes land first. Cases are calibrated to the
demo content — update them if the demo wiki grows.

Scoring per case:
  1.0  expected page at rank 1 (top1) or anywhere in top 3 (top3)
  0.5  top1 cases only: expected in top 3 but not rank 1
  0.0  absent

Run: python3 mcp-server/eval_search.py
Exit 1 below 0.70 mean — regression gate for ranking changes.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pathlib import Path

CASES = [
    ("mongodb setup", "mongodb", "top1"),
    ("python programming", "python", "top1"),
    ("task tracker project", "task-tracker", "top1"),
    ("jordan friend", "jordan", "top1"),
    ("who is alex", "profile", "top1"),
    ("college courses", "courses", "top1"),
    ("preferences", "preferences", "top1"),
    ("projects overview", "projects-index", "top1"),
    ("people I know", "people-index", "top3"),
    ("react mongodb stack", "task-tracker", "top3"),
    ("changelog history", "changelog", "top3"),
    ("wiki index", "index", "top3"),
    # natural-language hard cases, calibrated unambiguous against the enriched vault
    # (2026-12-19 — ambiguous probes deliberately excluded: "indexing advice"
    # honestly matches both the indexing-cautious person and the database page)
    ("my friend from college", "jordan-friend", "top1"),
    ("editor preferences", "preferences", "top1"),
    ("dark mode", "preferences", "top1"),
    # the question's subject is the task tracker; its own page names the database
    # in-context ("Database | [[mongodb]]"), so the project page is the correct
    # top1 — richer vault content (2026-12-19) properly surfaces it above the
    # generic database topic page.
    ("what database does the task tracker use", "task-tracker", "top1"),
    ("who is alex", "profile", "top1"),
    ("who designed the schema", "jordan-friend", "top1"),
    # typo tolerance: total-miss tokens expand by edit distance. top3 not top1 —
    # fuzzy-only evidence produces genuine ties among containing pages, and
    # mandating an order would be overfitting.
    ("prefrences", "preferences", "top3"),
    ("jordn", "jordan-friend", "top3"),
    # evaluator-style natural questions, calibrated 2026-12-19 against the
    # enriched vault: profile is the correct answer for person-level queries,
    # not a lazy fallback — it is the only page that names languages, contact
    # and hiring signals. Subject-focused phrasings must land on the subject.
    ("what programming languages does alex know", "profile", "top1"),
    ("how can I hire alex", "profile", "top1"),
    ("what are alex's career goals", "career-goals", "top1"),
    ("contact information", "profile", "top1"),
    ("how does search ranking work", "wiki-brain", "top1"),
    ("the task tracker's schema designer", "task-tracker", "top1"),
]


def main():
    import server
    eng = server.WikiEngine(Path(__file__).resolve().parent.parent / "wiki")
    total, got = len(CASES), 0.0
    rows = []
    for q, expect, mode in CASES:
        r = eng.search(q, limit=3)
        tops = [x["page"] for x in r]
        if mode == "top1":
            score = 1.0 if tops and expect in tops[0] else (0.5 if any(expect in t for t in tops) else 0.0)
        else:
            score = 1.0 if any(expect in t for t in tops) else 0.0
        got += score
        rows.append((score, q, tops))
    mean = got / total
    for score, q, tops in rows:
        mark = {1.0: "PASS", 0.5: "half", 0.0: "MISS"}[score]
        print(f"  {mark}  {q!r}: {tops[:3]}")

    # Generative invariants — zero-curation regression gates that scale with the
    # vault: every alias an author wrote and every anchor-text a linker wrote is
    # a naming declaration, and the engine must retrieve the named page for it.
    # Unlike the curated cases above, these grow automatically as the demo wiki
    # grows, so broad ranking regressions surface without hand-written cases.
    alias_pass = alias_total = 0
    for stem, page in eng.pages.items():
        for alias in getattr(page, "aliases", []) or []:
            if not isinstance(alias, str) or len(alias.strip()) < 3:
                continue
            alias_total += 1
            rs = eng.search(alias, limit=3)
            if any(r["page"] == stem or r["page"].endswith("/" + stem) for r in rs):
                alias_pass += 1
            else:
                print(f"  MISS  alias {alias!r} did not retrieve {stem}: {[r['page'] for r in rs]}")
    anchor_pass = anchor_total = 0
    for source_key, page in eng.pages.items():
        body = getattr(page, "body", "")
        for target, anchor in server._extract_wikilink_anchors(body):
            if len(anchor.strip()) < 4:
                continue
            resolved = eng._resolve_name(target)
            if not resolved or resolved == source_key:
                continue
            anchor_total += 1
            rs = eng.search(anchor, limit=3)
            if any(r["page"] == resolved or r["page"].endswith("/" + resolved) for r in rs):
                anchor_pass += 1
            else:
                print(f"  MISS  anchor {anchor!r} did not retrieve {resolved}: {[r['page'] for r in rs]}")
    alias_rate = alias_pass / max(alias_total, 1)
    anchor_rate = anchor_pass / max(anchor_total, 1)
    print(f"\nGENERATIVE: aliases {alias_pass}/{alias_total}, anchors {anchor_pass}/{anchor_total}")
    invariant_ok = alias_rate >= 0.95 and anchor_rate >= 0.90

    print(f"\nEVAL: mean {mean:.2f} over {total} cases ({'PASS' if mean >= 0.70 else 'FAIL'})")
    sys.exit(0 if mean >= 0.70 and invariant_ok else 1)


if __name__ == "__main__":
    main()
