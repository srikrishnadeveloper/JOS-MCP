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
    ("what database does the task tracker use", "mongodb", "top1"),
    ("who is alex", "profile", "top1"),
    ("who designed the schema", "jordan-friend", "top1"),
    # typo tolerance: total-miss tokens expand by edit distance. top3 not top1 —
    # fuzzy-only evidence produces genuine ties among containing pages, and
    # mandating an order would be overfitting.
    ("prefrences", "preferences", "top3"),
    ("jordn", "jordan-friend", "top3"),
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
    print(f"\nEVAL: mean {mean:.2f} over {total} cases ({'PASS' if mean >= 0.70 else 'FAIL'})")
    sys.exit(0 if mean >= 0.70 else 1)


if __name__ == "__main__":
    main()
