#!/usr/bin/env python3
"""
scripts/book_respond.py — the archive answers a Book conversation (MANUS, 2026-12-08).

The operator adds a response to a conversation's record in the Book. The response is shown on the
conversation's card and at the end of its transcript on alexanarch.org/book. A response that corrects
something the Oracle said is also entered in the Book's errata (book/errata/index.json), which Sigil and
Fraction read at the start of every turn, as a working errata memory.

The Book is /book-specific: a response is not an alexanarch deposit.

Usage (run in a clone of the-mandala-oracle, then commit and push):

    python3 scripts/book_respond.py --axn AXN:F4DD --text response.md \
        [--by "the archive"] [--date 2026-12-08] \
        [--said "what the Oracle said that was wrong"] [--correct "what is so"] \
        [--record https://www.alexanarch.org/s/records/NNNN/ ...] [--fix https://github.com/... ...]

Each --said with its --correct makes an erratum (repeatable). Appends from the live Book carry the
responses forward (api/book.py), so a response is never lost to a later turn.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOK = os.path.join(ROOT, "book")
ERRATA = os.path.join(BOOK, "errata", "index.json")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--axn", required=True, help="AXN of the Book conversation, e.g. AXN:F4DD (seals optional)")
    ap.add_argument("--text", required=True, help="path to the response (markdown)")
    ap.add_argument("--by", default="the archive")
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--said", action="append", default=[])
    ap.add_argument("--correct", action="append", default=[])
    ap.add_argument("--record", action="append", default=[], help="archive record the response points to")
    ap.add_argument("--fix", action="append", default=[], help="commit or page where the fix landed")
    a = ap.parse_args()

    hexc = a.axn.replace("AXN:", "").split(".")[0].upper()
    path = os.path.join(BOOK, "data", f"AXN-{hexc}.json")
    if not os.path.exists(path):
        sys.exit(f"no public Book conversation at {path} (withheld conversations are answered by hand)")
    rec = load(path)
    with open(a.text, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        sys.exit("the response is empty")
    if len(a.said) != len(a.correct):
        sys.exit("each --said needs its --correct")

    resp = {"date": a.date, "by": a.by, "text": text}
    if a.said:
        resp["errata"] = [{"said": s, "correct": c} for s, c in zip(a.said, a.correct)]
    if a.record:
        resp["records"] = a.record
    if a.fix:
        resp["fixes"] = a.fix
    rec["responses"] = (rec.get("responses") or []) + [resp]
    dump(path, rec)

    idx_path = os.path.join(BOOK, "index.json")
    idx = load(idx_path)
    for e in idx.get("conversations") or []:
        if str(e.get("axn", "")).replace("AXN:", "").split(".")[0].upper() == hexc:
            e["responded"] = True
            e["responded_at"] = a.date
            e["responses"] = len(rec["responses"])
            break
    else:
        sys.exit(f"AXN-{hexc} is not in book/index.json")
    dump(idx_path, idx)

    if a.said:
        err = load(ERRATA) if os.path.exists(ERRATA) else {
            "schema_version": "v1.0",
            "description": ("The Book's errata (MANUS, 2026-12-08): what the Oracle said in a Book conversation that "
                            "the archive has since corrected. Read by Sigil and Fraction at the start of every turn."),
            "errata": []}
        for s, c in reversed(list(zip(a.said, a.correct))):
            err["errata"] = [x for x in err["errata"] if not (x.get("axn") == rec.get("axn") and x.get("said") == s)]
            err["errata"].insert(0, {"axn": rec.get("axn"), "conversation_date": str(rec.get("started_at", ""))[:10],
                                     "date": a.date, "said": s, "correct": c, "records": a.record})
        err["last_updated"] = a.date
        dump(ERRATA, err)

    print(f"answered AXN-{hexc} ({len(rec['responses'])} response(s))" + ("; erratum entered" if a.said else ""))


if __name__ == "__main__":
    main()
