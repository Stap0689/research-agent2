#!/usr/bin/env python3
"""evidence_render.py -- rendered views and `verify-doc` (plan 0002 Phase B4/B5).

  render     --view asklog|evidence-set|ledger|deliverable (--notebook NB | --corpus DIR) [--out FILE]
  verify-doc FILE (--notebook NB | --corpus DIR) [--require-supported] [--min-chars N] [--json]

Views are generated markdown stamped with the registry hash; every number in them is computed.
Notes render only into asklog and ledger, never into the evidence set or the deliverable.

verify-doc replaces two earlier shell checkers and removes their measured
defects: it slices nothing (no heading cut, so a renamed or appended section is still checked),
extracts every quoted span at any length with any quote character plus every blockquote, splits at
ellipses and bracketed interpolations, and requires each fragment to be a substring of a registry
quote (tool-extracted from a located span). Exit 0 only when every fragment is registered; 4 when
any is not, or when the file holds no quotes at all (nothing verified is not a PASS); 3 when the
registry or corpus cannot be trusted (missing, drifted, broken chain). A failing backend can never
read as PASS, which was verify-addendum.sh's pipefail defect.

Plan 0003 B5 (verification at the point of use): on a registry that runs the evidence flow (it has rounds), every
finding the document cites (any F<n> token, or an unlocked finding's text) must be an active finding a witness has
locked, a quote is credited to a locked claim (a quote only unwitnessed claims carry is UNWITNESSED), and the
Accountability Record block must be the one `report` computes. Each failure fails the document.
"""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

import evidence_flow_state as fs
import evidence_schema as sc
import evidence_store as st
import evidence_text as et
from evidence_corpus import add_corpus_opts, corpus_root, load_corpus, segment_label
from evidence_io import EXIT_HITS, EXIT_OK, Usage, atomic_write_bytes, emit_json, encode, guard_out_path, now, read_text
from evidence_report import RECORD_HEAD, accountability_lines, compute_report

VIEWS = ("asklog", "evidence-set", "ledger", "deliverable")
SHORT_FRAGMENT_CHARS = 30       # the legacy verify.sh floor; fragments under it are counted, not exempted
TIER_CAPS = {
    sc.FindingTier.T1: "two or more independent authorities",
    sc.FindingTier.T2: "one authority; cite only with this cap",
    sc.FindingTier.T2_CEILING: "a corpus-wide absence has no asserting authority",
}


def _tally(d: dict) -> str:
    """`SUPPORTED 3, PENDING 1`: rendered views never print Python reprs, whose quote characters
    verify-doc would read as quotations."""
    return ", ".join(f"{k} {v}" for k, v in sorted(d.items(), key=lambda kv: str(kv[0]))) or "none"


def _ids(ids: list) -> str:
    return ", ".join(str(i) for i in ids) or "none"


# --------------------------------------------------------------------------- rendering


def _stamp(reg: st.Registry, view: str) -> List[str]:
    s = reg.stamp()
    return [f"<!-- ra2 view={view} notebook={s['notebook']} registry={str(s['head'])[:12]} items={s['items_sha'][:12]} "
            f"events={s['events']} corpus_v={s['corpus_version']} corpus_stable={str(s['corpus_stable_sha'])[:12]} "
            f"rendered={now()} -->",
            f"*Generated from the evidence registry (head `{str(s['head'])[:12]}`, items `{s['items_sha'][:12]}`, "
            f"corpus v{s['corpus_version']} `{str(s['corpus_stable_sha'])[:12]}`). Every count below is computed; "
            f"every quote was extracted by the tool from a located span.*", ""]


def _q(text: str) -> str:
    return text.replace("\n", " ")


def _segment_lines(c: dict, with_offsets: bool) -> List[str]:
    out = []
    segs = c.get("segments", [])
    gaps = c.get("gaps", [])
    for i, s in enumerate(segs):
        loc = f" raw {s['start']}-{s['end']}" if with_offsets else ""
        out.append(f"  > \"{_q(s['quote'])}\" ({s['sid'][:8]}, {segment_label(s)}{loc})")
        if i < len(gaps):
            out.append(f"  > [gap: {gaps[i]['class']}]")
    return out


def _absence_line(c: dict) -> str:
    a = c.get("absence")
    if not a:
        return "  absence: NO RECORD (run `claim absent`)"
    return (f"  absence {a['result']}: {a['totals']['hits']} hits in {a['totals']['sources']} sources over "
            f"{a['sources_searched']} evidence sources; {len(a['needles'])} needles; testability {a['testability']}; "
            f"{len(a.get('dispositions', {}))} hits disposed")


def render_asklog(reg: st.Registry) -> str:
    lines = _stamp(reg, "asklog") + ["# Ask log (generated)", ""]
    groups: Dict[str, List[dict]] = defaultdict(list)
    for c in reg.claims.values():
        groups[str((c.get("origin") or {}).get("ask") or "unassigned")].append(c)
    for ask in sorted(groups):
        cs = groups[ask]
        active = [c for c in cs if c["status"] == sc.STATUS_ACTIVE]
        grades = Counter(c["grade"] for c in active)
        lines += [f"## Ask {ask}", "",
                  f"{len(active)} active claims, {len(cs) - len(active)} retired; grades {_tally(grades)}", ""]
        for c in cs:
            status = "" if c["status"] == sc.STATUS_ACTIVE else f" RETIRED({c['retired']['reason']})"
            sentences = (c.get("origin") or {}).get("sentences") or []
            lines.append(f"- **{c['id']}** {c['kind']} {c['grade']}{status} `{c['hash'][:12]}`"
                         + (f" sentences {sentences}" if sentences else "") + f": {_q(c['text'])}")
            lines += _segment_lines(c, with_offsets=True)
            if c["kind"] == sc.ClaimKind.ABSENCE:
                lines.append(_absence_line(c))
            if c.get("count"):
                k = c["count"]
                lines.append(f"  count of `{k['needle']}` ({k['mode']}): {k['total']} in {k['sources_with_hits']} sources")
            if c.get("premises"):
                lines.append(f"  premises: {_ids(c['premises'])}")
            for n in c.get("notes", []):
                lines.append(f"  note: {_q(n['text'])}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _finding_block(reg: st.Registry, f: dict, deliverable: bool) -> List[str]:
    tier, detail = reg.finding_tier(f)
    cap = f.get("cap")
    if deliverable:
        cap_text = cap or TIER_CAPS.get(tier, str(tier))
        head = f"{_q(f['text'])} ({tier}: {_q(cap_text)})" if tier != sc.FindingTier.INFERENCE \
            else f"{_q(f['text'])} (INFERENCE: the author's argument over sources, not a corpus claim)"
        lines = [f"**{f['id']}.** {head}", ""]
    else:
        lines = [f"### {f['id']} - {tier}" + (" - LOAD-BEARING" if f.get("load_bearing") else ""), "",
                 _q(f["text"]), "",
                 f"Computed: {len(detail['groups'])} independence group(s) ({_ids(detail['groups'])}); supported "
                 f"{_ids(detail['supported'])}; pending {_ids(detail['pending'])}; retired supports "
                 f"{_ids(detail['retired_supports'])}; against {_ids(detail['against'])}"
                 + (f"; cap: {_q(cap)}" if cap else ""), ""]
    for cid in f.get("supports", []):
        c = reg.claims.get(cid)
        if not c or c["status"] != sc.STATUS_ACTIVE:
            continue
        if deliverable and c["grade"] not in (sc.Grade.SUPPORTED, sc.Grade.ABSENT):
            continue
        if c["kind"] == sc.ClaimKind.ABSENCE:
            a = c.get("absence") or {}
            if a.get("result") in (sc.AbsenceResult.ABSENT, sc.AbsenceResult.HITS_DISPOSED):
                lines.append(f"- Not in the corpus: {_q(c['text'])} ({a['sources_searched']} evidence sources searched, "
                             f"{a['totals']['hits']} hits, {len(a.get('dispositions', {}))} disposed)")
            elif not deliverable:
                lines.append(f"- {cid} ABSENCE {c['grade']}: {_q(c['text'])} ({_absence_line(c).strip()})")
            continue
        label = "" if deliverable else f"{cid} {c['kind']} {c['grade']}: "
        lines.append(f"- {label}{_q(c['text'])}")
        lines += _segment_lines(c, with_offsets=not deliverable)
    if not deliverable:
        for cid in f.get("against", []):
            c = reg.claims.get(cid)
            if c and c["status"] == sc.STATUS_ACTIVE:
                lines.append(f"- AGAINST {cid} {c['grade']}: {_q(c['text'])}")
                lines += _segment_lines(c, with_offsets=True)
    lines.append("")
    return lines


def render_evidence_set(reg: st.Registry) -> str:
    rep = compute_report(reg)
    lines = _stamp(reg, "evidence-set") + ["# Evidence set (generated)", ""]
    claims_sec = rep["claims"]
    lines += [f"Claims: {claims_sec['active']} active ({claims_sec['retired']} retired); grades "
              f"{_tally(claims_sec['by_grade'])}; weakest tier {_tally(claims_sec['by_weakest_tier'])}; segments "
              f"{claims_sec['segments']['total']} ({_tally(claims_sec['segments']['by_tier'])}). Findings: "
              f"{rep['findings']['total']} ({_tally(rep['findings']['by_tier'])}). Sources cited: "
              f"{rep['sources']['cited']}.", ""]
    for kind in (sc.FindingKind.FINDING, sc.FindingKind.ABSENCE, sc.FindingKind.INFERENCE):
        fs = [f for f in reg.findings.values() if f["kind"] == kind]
        if not fs:
            continue
        lines += [f"## {kind} findings", ""]
        for f in fs:
            lines += _finding_block(reg, f, deliverable=False)
    lines += ["## Absence records", ""]
    for cl in reg.active_claims().values():
        if cl["kind"] == sc.ClaimKind.ABSENCE:
            lines.append(f"- {cl['id']} {cl['grade']}: {_q(cl['text'])}")
            lines.append(_absence_line(cl))
            a = cl.get("absence") or {}
            for h in a.get("hits", []):
                d = a.get("dispositions", {}).get(h["key"], {}).get("disposition", "UNDISPOSED")
                lines.append(f"    hit {h['key']} {h['sid'][:8]} {h['tier']} {h['needle_kind']}: \"{_q(h['text'])}\" -> {d}")
    lines.append("")
    if rep["counts"]:
        lines += ["## Counts", ""]
        for row in rep["counts"]:
            lines.append(f"- {row['id']} `{row['needle']}` ({row['mode']}, {row['scope'][:8]}): {row['total']} "
                         f"(whole-word {row['whole_word_total']}) in {row['sources_with_hits']} sources")
        lines.append("")
    lines += ["## Concentration (computed)", "", "| Source | Claims | Share |", "|---|---|---|"]
    for row in rep["sources"]["concentration"]:
        lines.append(f"| `{row['sid'][:8]}` | {row['claims']} | {row['share']:.1%} |")
    lines.append("")
    retired = [cl for cl in reg.claims.values() if cl["status"] == sc.STATUS_RETIRED]
    if retired:
        lines += ["## Retired claims (do not use)", ""]
        for cl in retired:
            lines.append(f"- {cl['id']} {cl['retired']['reason']}: {_q(cl['text'])}"
                         + (f" -> {_ids(cl['retired']['successors'])}" if cl['retired'].get('successors') else ""))
        lines.append("")
    return "\n".join(lines) + "\n"


def render_ledger(reg: st.Registry) -> str:
    lines = _stamp(reg, "ledger") + ["# Lead ledger (generated)", "", "| Lead | Disposition | Round | Text |", "|---|---|---|---|"]
    for ld in reg.leads.values():
        d = ld.get("disposition") or {}
        extra = ", ".join(f"{k}={v}" for k, v in d.items() if k != "kind")
        lines.append(f"| {ld['id']} | {d.get('kind')}{(' (' + extra + ')') if extra else ''} | {ld.get('round')} | {_q(ld['text'])} |")
    lines.append("")
    notes = [(ld["id"], n) for ld in reg.leads.values() for n in ld.get("notes", [])]
    if notes:
        lines += ["## Notes", ""] + [f"- {lid}: {_q(n['text'])}" for lid, n in notes] + [""]
    return "\n".join(lines) + "\n"


def render_deliverable(reg: st.Registry) -> str:
    """The deliverable view: active tiered findings, then INFERENCE; omitted and retired counts in the header."""
    lines = _stamp(reg, "deliverable") + ["# Findings (generated deliverable)", ""]
    active = [f for f in reg.findings.values() if f.get("status") != sc.STATUS_RETIRED]     # plan 0004 A3
    tiers = {f["id"]: reg.finding_tier(f)[0] for f in active}
    shown = [f for f in active if f["kind"] != sc.FindingKind.INFERENCE and tiers[f["id"]] in TIER_CAPS]
    shown_ids = {f["id"] for f in shown}
    omitted = [f["id"] for f in active if f["kind"] != sc.FindingKind.INFERENCE and f["id"] not in shown_ids]
    retired = len(reg.findings) - len(active)
    lines += [f"{len(shown)} findings carry a computed tier; {len(omitted)} unsupported finding(s) omitted"
              + (f" ({', '.join(omitted)})" if omitted else "")
              + (f"; {retired} retired finding(s) left out" if retired else "") + ".", ""]
    for f in shown:
        lines += _finding_block(reg, f, deliverable=True)
    inferences = [f for f in active if f["kind"] == sc.FindingKind.INFERENCE]
    if inferences:
        lines += ["## Reasoning (INFERENCE, not corpus findings)", ""]
        for f in inferences:
            lines += _finding_block(reg, f, deliverable=True)
    return "\n".join(lines) + "\n"


RENDERERS = {"asklog": render_asklog, "evidence-set": render_evidence_set, "ledger": render_ledger,
             "deliverable": render_deliverable}


def cmd_render(args: argparse.Namespace) -> int:
    if args.view not in VIEWS:
        raise Usage(f"--view must be one of {VIEWS}")
    root = corpus_root(args)
    out = None
    if args.out:
        out = guard_out_path(args.out, [(root, "notebook evidence dir (it holds the registry, the manifest and the "
                                               "corpus; views belong in library/)")])
    corpus = load_corpus(root)
    with st.open_registry(root, write=False) as reg:
        reg.check_corpus(corpus)
        text = RENDERERS[args.view](reg)
    if out is not None:
        atomic_write_bytes(out, encode(text))
        print(f"{args.view} -> {out} ({len(text)} chars)")
    else:
        print(text, end="")
    return EXIT_OK


# --------------------------------------------------------------------------- verify-doc


# Quote characters are built from codepoints so this source stays pure ASCII (no invisible literals).
_LDQ, _RDQ, _LSQ, _RSQ, _LAQ, _RAQ = (chr(c) for c in (0x201C, 0x201D, 0x2018, 0x2019, 0x00AB, 0x00BB))
_HELLIP = chr(0x2026)
_QUOTE_PATTERNS = (
    ("double", re.compile(r'"([^"]+)"')),
    ("curly", re.compile(_LDQ + "([^" + _RDQ + "]+)" + _RDQ)),
    ("guillemet", re.compile(_LAQ + "([^" + _RAQ + "]+)" + _RAQ)),
    ("single-curly", re.compile(_LSQ + "([^" + _RSQ + "]+)" + _RSQ)),
    # ASCII single quotes: opens after a non-alphanumeric, closes before one; an interior apostrophe
    # is allowed only between letters ("it's"), so `the model's output` does not open a span.
    ("single", re.compile(r"(?<![A-Za-z0-9])'((?:[^']|(?<=[A-Za-z])'(?=[A-Za-z]))+)'(?![A-Za-z0-9])")),
)
_PARAGRAPH = re.compile(r"\n[ \t]*\n")
_BRACKET = re.compile(r"\[[^\]]*\]")
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|" + _HELLIP + r")\s*")
_MARKUP = re.compile(r"\*\*|\*|__|(?<!\w)_|_(?!\w)|`|~~")
_STRIP_CHARS = "\"' " + _LDQ + _RDQ + _LSQ + _RSQ + _LAQ + _RAQ


def _clean(fragment: str) -> str:
    frag = _MARKUP.sub("", fragment)
    frag = re.sub(r"\s+", " ", frag).strip()
    return frag.strip(_STRIP_CHARS).strip()


def _fragments(text: str) -> List[str]:
    """Split a quoted span at bracketed interpolations and ellipses; each piece is checked alone."""
    out = []
    for piece in _BRACKET.split(text):
        for frag in _ELLIPSIS.split(piece):
            frag = _clean(frag)
            if frag:
                out.append(frag)
    return out


def extract_quotes(text: str) -> List[dict]:
    """Every quoted span in a document, with no slicing: blockquote runs (as a whole when they hold
    no inner quote, else their inner quotes) and every quote-delimited span in every paragraph."""
    found: List[dict] = []
    lines = text.split("\n")
    in_block: List[Tuple[int, str]] = []

    def flush_block() -> None:
        if not in_block:
            return
        start = in_block[0][0]
        joined = " ".join(ln.lstrip(">").strip() for _, ln in in_block)
        inner = _spans(joined)
        if inner:
            found.extend({"line": start, "kind": "blockquote-inner", "text": t} for _, t in inner)
        else:
            found.append({"line": start, "kind": "blockquote", "text": joined})
        in_block.clear()

    for n, ln in enumerate(lines, 1):
        if ln.lstrip().startswith(">"):
            in_block.append((n, ln.lstrip()))
        else:
            flush_block()
    flush_block()

    # Paragraph boundaries by real offsets (a blank line may carry spaces), so every reported line
    # number is exact.
    breaks = list(_PARAGRAPH.finditer(text))
    starts = [0] + [m.end() for m in breaks]
    ends = [m.start() for m in breaks] + [len(text)]
    for start, end in zip(starts, ends):
        para = text[start:end]
        line_no = text.count("\n", 0, start) + 1
        body = "\n".join(ln for ln in para.split("\n") if not ln.lstrip().startswith(">"))
        found.extend({"line": line_no, "kind": kind, "text": t} for kind, t in _spans(body))
    return found


def _spans(text: str) -> List[Tuple[str, str]]:
    return [(kind, m.group(1)) for kind, pat in _QUOTE_PATTERNS for m in pat.finditer(text)]


class QuoteRef(NamedTuple):
    cid: str
    sid: str
    grade: str
    ci: str
    locked: bool


def _registry_quotes(reg: st.Registry) -> List[QuoteRef]:
    """One row per segment of every active claim: the claim, its source, grade, the ci form of the quote, locked."""
    return [QuoteRef(c["id"], s["sid"], c["grade"], et.Folded(s["quote"]).ci, sc.is_locked(c))
            for c in reg.active_claims().values() for s in c.get("segments", [])]


# A finding reference: any F<n> token (pyreview Phase B C3/S4: `[F2, F3]`, `(F2)`, `**F2:**` and `F2:` are all citations,
# and a gate that fails open on a format it did not foresee is the worst failure mode). A token that names no registry
# finding is UNKNOWN and fails the document: prose like "F1 score" must be rephrased in a deliverable.
FINDING_REF = re.compile(r"(?<![A-Za-z0-9])F([0-9]{1,6})(?![A-Za-z0-9])")


def _finding_state(f: Optional[dict]) -> str:
    if f is None:
        return "UNKNOWN"
    if f.get("status") != sc.STATUS_ACTIVE:
        return "RETIRED"
    return "OK" if sc.is_locked(f) else "UNLOCKED"


def without_record(text: str, record: List[str]) -> str:
    """The document with its Accountability Record block removed (plan 0004 A5, d-10): from the header line, every
    following line that is exactly a line `report` computes, up to the first line that is not. The record names an
    unlocked finding by id ("unlocked F2") and must be pasted verbatim, so it is not a citation; a line that is not the
    computed record (an edited count, a citation slipped under the header) is not exempt and is scanned as prose."""
    computed = {ln for ln in record if ln}
    out: List[str] = []
    in_block = False
    for ln in text.split("\n"):
        if ln.strip() == RECORD_HEAD:
            in_block = True
            continue
        if in_block and ln.rstrip() in computed:
            continue
        in_block = False
        out.append(ln)
    return "\n".join(out)


def cited_findings(reg: st.Registry, text: str, record: Optional[List[str]] = None) -> List[dict]:
    """Every finding the document cites, by any F<n> token or by carrying, verbatim (case and Unicode folded), the full
    text of a finding that is not OK: an unlocked active one, or a RETIRED one whose text no active locked finding
    carries (plan 0004 A3; pyreview A Security-Ops: a FAILed wording pasted in after `finding edit`). States: OK (active
    and locked), UNLOCKED, RETIRED or UNKNOWN. The Accountability Record block is not prose (`without_record`; `record`
    is the block `report` computes)."""
    text = without_record(text, record if record is not None else accountability_lines(compute_report(reg)))
    cited = {f"F{int(m.group(1))}" for m in FINDING_REF.finditer(text)}
    folded = et.Folded(text).ci
    ok_texts = {et.Folded(f.get("text") or "").ci for f in reg.findings.values()
                if f.get("status") == sc.STATUS_ACTIVE and sc.is_locked(f)}

    def not_ok(f: dict) -> bool:
        if f.get("status") == sc.STATUS_ACTIVE:
            return not sc.is_locked(f)
        return et.Folded(f.get("text") or "").ci not in ok_texts
    by_text = {fid for fid, f in reg.findings.items() if fid not in cited and not_ok(f)
               and et.Folded(f.get("text") or "").ci in folded}
    rows = [{"id": fid, "status": _finding_state(reg.findings.get(fid))} for fid in sorted(cited, key=fs.id_order)]
    rows += [{"id": fid, "status": f"{_finding_state(reg.findings[fid])} (cited by text)"}
             for fid in sorted(by_text, key=fs.id_order)]
    return rows


def record_problem(reg: st.Registry, text: str, record: Optional[List[str]] = None) -> Optional[str]:
    """Why the document's Accountability Record does not match the registry (pyreview Phase B S2): the block `report`
    prints must appear in the document line for line, so an edited count or a missing block fails the deliverable."""
    lines = [ln for ln in (record if record is not None else accountability_lines(compute_report(reg))) if ln]
    missing = [ln for ln in lines if ln not in text]
    if len(missing) == len(lines):
        return "the ACCOUNTABILITY RECORD block is missing; paste the block `evidence.py report` prints"
    if missing:
        return f"{len(missing)} line(s) of the ACCOUNTABILITY RECORD differ from what `report` computes now: {missing[0][:100]!r}"
    return None


def _quote_row(index: List[QuoteRef], q: dict, frag: str, key: str, witnessed: bool, require_supported: bool) -> dict:
    """One fragment's row: UNREGISTERED when no registry quote holds it; otherwise credited to a locked claim first,
    then to a SUPPORTED one, and OK, UNWITNESSED (on a flow registry, only unlocked claims carry it) or NOT-SUPPORTED
    (with --require-supported)."""
    row = {"line": q["line"], "kind": q["kind"], "text": frag, "chars": len(frag)}
    matches = [m for m in index if key in m.ci]
    if not matches:
        return dict(row, status="UNREGISTERED")
    pool = [m for m in matches if m.locked] or matches
    m = next((m for m in pool if m.grade == sc.Grade.SUPPORTED), pool[0])
    row.update(status="OK", claim=m.cid, sid=m.sid, grade=m.grade, matches=len(matches), locked=m.locked)
    if witnessed and not m.locked:
        row["status"] = "UNWITNESSED"
    elif require_supported and m.grade != sc.Grade.SUPPORTED:
        row["status"] = "NOT-SUPPORTED"
    return row


def _doc_verdict(rows: List[dict], bad_findings: List[dict], record: Optional[str]) -> Tuple[str, int]:
    """The document's verdict line and exit code from its rows, its badly cited findings and its record problem."""
    if not rows:
        return "FAIL: the document holds no quotes; nothing was verified (not a PASS)", EXIT_HITS
    tally = Counter(r["status"] for r in rows)
    if tally["UNREGISTERED"] or tally["NOT-SUPPORTED"] or tally["UNWITNESSED"] or bad_findings or record:
        return (f"FAIL: {tally['UNREGISTERED']} unregistered quote(s), {tally['NOT-SUPPORTED']} from non-SUPPORTED "
                f"claims, {tally['UNWITNESSED']} only unwitnessed claims carry, {len(bad_findings)} cited finding(s) "
                f"not locked {[f['id'] + ' ' + f['status'] for f in bad_findings]}"
                + (f"; {record}" if record else ""), EXIT_HITS)
    return f"PASS: {len(rows)} quote fragments, every one a registered tool-extracted quote", EXIT_OK


def verify_doc(reg: st.Registry, text: str, min_chars: int = 1, require_supported: bool = False) -> dict:
    """Every quoted fragment of a document against the registry's tool-extracted quotes (`_quote_row` grades each
    fragment once; a repeated fragment is checked once). On a registry that runs the flow (it has rounds; plan 0003
    B5) a quote only unlocked claims carry is UNWITNESSED, every finding the document cites (any F<n> token, or an
    unlocked finding's text) must be active and locked, and the Accountability Record block must match what `report`
    computes. Exit 0 only when none of UNREGISTERED, NOT-SUPPORTED (with --require-supported), UNWITNESSED, a bad
    finding or a record problem occurs; 4 otherwise, including a document with no quotes at all (`_doc_verdict`)."""
    index = _registry_quotes(reg)
    witnessed = bool(reg.flow.get("rounds"))          # the flow's locks exist only on a registry that runs it
    rows = []
    seen = set()
    for q in extract_quotes(text):
        for frag in _fragments(q["text"]):
            key = et.Folded(frag).ci
            if len(frag) < min_chars or not key or key in seen:
                continue
            seen.add(key)
            rows.append(_quote_row(index, q, frag, key, witnessed, require_supported))
    tally = Counter(r["status"] for r in rows)
    block = accountability_lines(compute_report(reg)) if witnessed else []      # computed once for both checks
    findings = cited_findings(reg, text, block) if witnessed else []
    bad_findings = [f for f in findings if f["status"] != "OK"]
    record = record_problem(reg, text, block) if witnessed else None
    verdict, code = _doc_verdict(rows, bad_findings, record)
    return {"stamp": reg.stamp(), "fragments": len(rows), "unregistered": tally["UNREGISTERED"],
            "not_supported": tally["NOT-SUPPORTED"], "unwitnessed": tally["UNWITNESSED"],
            "short_fragments": sum(1 for r in rows if r["chars"] < SHORT_FRAGMENT_CHARS),
            "registry_quotes": len(index), "findings": findings, "record": record, "verdict": verdict, "exit": code,
            "rows": rows}


def cmd_verify_doc(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    text = read_text(path, "document")
    if args.min_chars < 1:
        raise Usage("--min-chars must be at least 1")
    root = corpus_root(args)
    corpus = load_corpus(root)
    with st.open_registry(root, write=False) as reg:
        reg.check_corpus(corpus)
        result = verify_doc(reg, text, args.min_chars, args.require_supported)
    if args.json:
        emit_json(result)
    else:
        print(f"verify-doc {path.name}: {result['fragments']} fragments against {result['registry_quotes']} registry quotes "
              f"(registry {str(result['stamp']['head'])[:12]})")
        for r in result["rows"]:
            if r["status"] == "OK":
                print(f"  OK   line {r['line']} {r['claim']} {r['sid'][:8]} {r['grade']}: {r['text'][:80]!r}")
            else:
                print(f"  {r['status']} line {r['line']} ({r['chars']} chars): {r['text'][:120]!r}")
        for f in result["findings"]:
            print(f"  finding {f['id']} {f['status']}")
        if result.get("record"):
            print(f"  record: {result['record']}")
        print(result["verdict"])
    return result["exit"]


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("render", help="generate a view (asklog, evidence-set, ledger, deliverable) from the registry")
    p.add_argument("--view", required=True)
    p.add_argument("--out")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("verify-doc", help="every quote in FILE must be a registered tool-extracted quote")
    p.add_argument("file")
    p.add_argument("--require-supported", action="store_true")
    p.add_argument("--min-chars", type=int, default=1)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_verify_doc)
