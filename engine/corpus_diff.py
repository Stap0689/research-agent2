#!/usr/bin/env python3
"""corpus_diff.py -- explain every sha delta between a notebook corpus and a frozen legacy dump.

A one-off forensic tool (plan 0002 Phase A success criterion), kept out of the long-lived
evidence.py. Usage:

  corpus_diff.py (--notebook NB | --corpus DIR) --frozen FROZEN-MANIFEST.json --legacy-dir DIR [--json]

Exit 0 when every delta is accounted for (IDENTICAL or EXPLAINED by a known transform), 4 when any
source stays CONTENT_CHANGED, 1 usage, 3 refused.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import evidence_text as et  # noqa: E402
from evidence_corpus import IMAGE_URL_RE, Corpus, add_corpus_opts, corpus_root, load_corpus, stable_text  # noqa: E402
from evidence_io import (EXIT_HITS, EXIT_OK, Refused, UsageParser, collapse_ws, configure_stdout,  # noqa: E402
                         emit_json, encode, read_json, run_main, sha256_bytes)

TRANSFORMS = (
    ("raw", lambda s: s),
    ("ws-collapse", collapse_ws),
    ("ws-collapse+strip", lambda s: collapse_ws(s).strip()),
    ("split-join", lambda s: " ".join(s.split())),
    ("ws-collapse+nl", lambda s: collapse_ws(s).strip() + "\n"),
)


def _first_diff(a: str, b: str) -> int:
    """Index of the first differing character, or -1 when equal. Bisects on slice equality."""
    n = min(len(a), len(b))
    if a[:n] == b[:n]:
        return n if len(a) != len(b) else -1
    lo, hi = 0, n          # a[:lo] == b[:lo]; a[:hi] != b[:hi]
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid
    return lo


def _classify_row(raw: str, frozen_sha: str, legacy_text: Optional[str], legacy_matches_frozen: bool) -> dict:
    """status IDENTICAL / EXPLAINED (with the transform) / CONTENT_CHANGED (with detail)."""
    matched = next((name for name, fn in TRANSFORMS if sha256_bytes(encode(fn(raw))) == frozen_sha), None)
    if matched == "raw":
        return {"status": "IDENTICAL"}
    if matched:
        return {"status": "EXPLAINED", "transform": matched}
    # Image tokens are compared only against a legacy file that itself matches the frozen sha, so
    # the explanation is checked against the frozen record, never against a drifted copy.
    if legacy_text is not None and legacy_matches_frozen:
        legacy_stable = stable_text(legacy_text)
        raw_stable = stable_text(raw)
        rotated = next((name for name, fn in TRANSFORMS if fn(raw_stable) == legacy_stable), None)
        if rotated:
            return {"status": "EXPLAINED", "transform": f"{rotated}+image-token-rotation",
                    "image_urls": len(IMAGE_URL_RE.findall(raw))}
    row = {"status": "CONTENT_CHANGED"}
    if legacy_text is not None:
        new_c, old_c = collapse_ws(raw).strip(), collapse_ws(legacy_text).strip()
        at = _first_diff(new_c, old_c)
        row.update(new_chars=len(new_c), legacy_chars=len(old_c), first_diff=at,
                   new_at=new_c[max(0, at - 60):at + 60] if at >= 0 else "",
                   legacy_at=old_c[max(0, at - 60):at + 60] if at >= 0 else "",
                   squeezed_equal=et.squeeze(new_c) == et.squeeze(old_c))
    return row


def _diff_row(key: str, frozen_sha: str, corpus: Corpus, legacy_dir: Path) -> dict:
    row = {"legacy": key, "frozen_sha": frozen_sha}
    legacy_files = sorted(legacy_dir.glob(f"{key}*.txt"))
    legacy_text = None
    if legacy_files:
        legacy_bytes = legacy_files[0].read_bytes()
        legacy_text = legacy_bytes.decode("utf-8", "surrogatepass")
        row["legacy_file_matches_frozen"] = sha256_bytes(legacy_bytes) == frozen_sha
    cands = [sid for sid in corpus.by_sid if sid.startswith(key)]
    if len(cands) != 1:
        row.update(status="MISSING_IN_NEW" if not cands else "AMBIGUOUS", candidates=cands)
        return row
    sid = cands[0]
    row.update(sid=sid, title=corpus.by_sid[sid].get("title"))
    row.update(_classify_row(corpus.raw(sid), frozen_sha, legacy_text, bool(row.get("legacy_file_matches_frozen"))))
    return row


def _print_corpus_diff(label: str, frozen_path: str, rows: List[dict], new_only: List[dict],
                       tally: Dict[str, int], unexplained: int) -> None:
    print(f"corpus-diff: {label} vs {frozen_path} ({len(rows)} frozen sources)")
    for r in rows:
        line = f"  {r['legacy']} {r['status']}{(' via ' + r['transform']) if r.get('transform') else ''}"
        if r["status"] == "CONTENT_CHANGED":
            line += (f" new {r.get('new_chars')} vs legacy {r.get('legacy_chars')} chars, first diff at "
                     f"{r.get('first_diff')}, squeezed-equal {r.get('squeezed_equal')}")
        print(line)
        if r["status"] == "CONTENT_CHANGED" and r.get("first_diff", -1) >= 0:
            print(f"      new:    ...{r['new_at']}...")
            print(f"      legacy: ...{r['legacy_at']}...")
    for n in new_only:
        print(f"  NEW_ONLY {n['sid'][:8]} role={n['role']} | {n['title']}")
    print(f"tally {tally}; new-only {len(new_only)}; unexplained {unexplained}")


def cmd_corpus_diff(args: argparse.Namespace) -> int:
    corpus = load_corpus(corpus_root(args))
    frozen_path = Path(args.frozen).expanduser()
    frozen = read_json(frozen_path, "frozen manifest")
    frozen_sha = frozen.get("corpus_dump_sha256") if isinstance(frozen, dict) else None
    if not isinstance(frozen_sha, dict) or not frozen_sha:
        raise Refused(f"{frozen_path} has no non-empty corpus_dump_sha256 map; nothing to compare")
    legacy_dir = Path(args.legacy_dir).expanduser()
    if not legacy_dir.is_dir():
        raise Refused(f"legacy dir {legacy_dir} is not a directory")
    rows = [_diff_row(key, frozen_sha[key], corpus, legacy_dir) for key in sorted(frozen_sha)]
    matched_new = {r["sid"] for r in rows if r.get("sid")}
    new_only = [{"sid": sid, "title": s.get("title"), "role": s.get("role")}
                for sid, s in sorted(corpus.by_sid.items()) if sid not in matched_new]
    tally = dict(Counter(r["status"] + (":" + r["transform"] if r.get("transform") else "") for r in rows))
    unexplained = sum(1 for r in rows if r["status"] not in ("IDENTICAL", "EXPLAINED"))
    summary = {"corpus": dict(corpus.provenance(), label=corpus.label), "frozen_count": len(frozen_sha),
               "new_count": len(corpus.by_sid), "tally": tally, "new_only": new_only, "unexplained": unexplained}
    if args.json:
        emit_json({"summary": summary, "rows": rows})
    else:
        _print_corpus_diff(corpus.label, str(frozen_path), rows, new_only, tally, unexplained)
    return EXIT_HITS if unexplained else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    ap = UsageParser(prog="corpus_diff.py", description=__doc__.split("\n\n")[0])
    add_corpus_opts(ap)
    ap.add_argument("--frozen", required=True, help="a FROZEN-MANIFEST json with corpus_dump_sha256")
    ap.add_argument("--legacy-dir", required=True)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    configure_stdout()
    return run_main(cmd_corpus_diff, build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
