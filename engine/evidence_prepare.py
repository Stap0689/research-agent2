#!/usr/bin/env python3
"""evidence_prepare.py -- claim preparation and the absence/count runs (plan 0002 Phase B1; split out
of evidence_store in Phase C, T-0002-b-7).

`prepare_claim` validates one claim spec against the corpus and the registry without mutating
either: every quote comes out of `select_span`, so the actor never types quote text. `run_absence`
and `run_count` compute the full-corpus records ABSENCE and COUNT claims carry; every number is
computed here, never typed.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import difflib
import functools
import re
from typing import Dict, List, Optional, Tuple

import evidence_lint as lint
import evidence_text as et
from evidence_corpus import ROLES, Corpus, SpanError, select_span
from evidence_io import Refused, Usage, now, printable
from evidence_schema import (PREMISE_KINDS, SEGMENT_KINDS, STATUS_RETIRED, ClaimKind, CountMode, GapClass, Grade,
                             absence_result, hit_key, parse_enum)
from evidence_store import Registry

LINEAGE_SIMILARITY = 0.90        # a new claim this close to a retired or FAILED one needs --successor-of
ABSENCE_CONTEXT = 300            # chars of context stored around each absence hit


# --------------------------------------------------------------------------- preparing claims


def parse_sentences(value: Optional[object]) -> List[int]:
    """'2,3-5' or [2, 3] -> [2, 3, 4, 5]."""
    if value is None or value == "":
        return []
    if isinstance(value, list):
        if not all(isinstance(v, int) and v > 0 for v in value):
            raise Usage("sentences must be positive integers")
        return sorted(set(value))
    out = set()
    for part in str(value).split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise Usage(f"bad sentence spec {part!r}; use 2,3-5")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if a < 1 or b < a:
            raise Usage(f"bad sentence range {part!r}")
        out.update(range(a, b + 1))
    return sorted(out)


@functools.lru_cache(maxsize=4096)
def _squeezed(text: str) -> str:
    """Memoized squeeze: an import re-checks the same retired texts once per spec."""
    return et.squeeze(text)


def _similar(me: str, other: str) -> bool:
    """ratio() >= LINEAGE_SIMILARITY, gated by its two cheap upper bounds (both are >= ratio(), so
    the match set is identical and the expensive pass runs only on plausible pairs)."""
    m = difflib.SequenceMatcher(None, me, other, autojunk=False)
    return (m.real_quick_ratio() >= LINEAGE_SIMILARITY and m.quick_ratio() >= LINEAGE_SIMILARITY
            and m.ratio() >= LINEAGE_SIMILARITY)


def lineage_matches(text: str, candidates: Dict[str, dict]) -> List[str]:
    """Candidates (retired claims, and the claims a witness FAILed that await remediation) this text is a
    near-copy of (equal, contained either way, or ratio >= 0.90 on the squeezed forms); a successor
    must be declared for any of them."""
    me = _squeezed(text)
    if len(me) < et.MIN_TESTABLE_SQUEEZED:
        return []
    out = []
    for cid, c in candidates.items():
        other = _squeezed(c.get("text") or "")
        if other and (me == other or me in other or other in me or _similar(me, other)):
            out.append(cid)
    return out


def locate_segment(corpus: Corpus, sid: str, find: str, occurrence: Optional[int], allow_fuzzy: bool) -> dict:
    hit, of = select_span(corpus, sid, find, occurrence, allow_fuzzy)
    raw = corpus.raw(sid)
    return {"sid": sid, "start": hit.start, "end": hit.end, "tier": str(hit.tier), "variant": hit.variant,
            "case_exact": hit.case_exact, "find": find, "occurrence": 1 if occurrence is None else occurrence,
            "of": of, "quote": raw[hit.start:hit.end]}


def relocate_segments(corpus: Corpus, segments: object) -> Tuple[int, Optional[str]]:
    """(segments that re-locate, the first problem) for a witness's `[{sid, find[, occurrence]}]` list: a
    witness's or a territory thread's locators are re-located through `select_span`, never trusted. None
    or a missing list is zero segments and no problem; a malformed list is a problem."""
    if segments is None:
        return 0, None
    if not isinstance(segments, list):
        return 0, "segments is not a list"
    for i, s in enumerate(segments, 1):
        if not isinstance(s, dict) or not isinstance(s.get("sid"), str) or not isinstance(s.get("find"), str):
            return 0, f"segment {i} needs sid and find"
        occ = s.get("occurrence")
        try:
            select_span(corpus, corpus.resolve_sid(s["sid"]), s["find"], occ if isinstance(occ, int) and occ else None)
        except (SpanError, Usage, Refused) as exc:
            return 0, f"segment {i} does not re-locate: {exc}"
    return len(segments), None


def _value_in_quotes(value: str, segments: List[dict]) -> bool:
    v = et.Folded(value)
    for s in segments:
        doc = et.Folded(s["quote"])
        for j in et.find_all(doc.ci, v.ci):
            st, en = doc.raw_span("ci", j, len(v.ci))
            if doc.boundary_ok(st, en, v.ci):
                return True
    return False


def _str_list(spec: dict, name: str) -> List[str]:
    """A staging-file field that is one string or a list of strings; anything else is Usage."""
    value = spec.get(name)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Usage(f"{name} must be a string or a list of strings")
    return list(value)


def _occurrences(spec: dict, n_finds: int) -> List[Optional[int]]:
    raw = spec.get("occurrence")
    if raw is None:
        raw = [None] * n_finds
    elif isinstance(raw, int):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) != n_finds:
        raise Usage("--occurrence must be given once per --find (use 0 for 'unique')")
    out: List[Optional[int]] = []
    for o in raw:
        if o is None or o == 0:
            out.append(None)
        elif isinstance(o, int) and not isinstance(o, bool):
            out.append(o)
        else:
            raise Usage(f"occurrence must be an integer, got {o!r}")
    return out


def _build_segments(corpus: Corpus, kind: ClaimKind, sid: Optional[str], finds: List[str],
                    occurrences: List[Optional[int]], allow_fuzzy: bool) -> List[dict]:
    """One located segment per --find. Quote-bearing kinds need a source and a find; any other kind
    may carry segments, but a find always needs its source."""
    if kind in SEGMENT_KINDS and (not sid or not finds):
        raise Usage(f"{kind} claims need --sid and at least one --find")
    if finds and not sid:
        raise Usage("--find needs --sid")
    return [locate_segment(corpus, sid, find, occ, allow_fuzzy) for find, occ in zip(finds, occurrences)]


def _claim_text(kind: ClaimKind, text: str, segments: List[dict]) -> str:
    """A QUOTE claim's text is its extracted span (a differing --text is refused); every other kind's
    text is the actor's proposition and must be given."""
    if kind == ClaimKind.QUOTE:
        extracted = " ... ".join(s["quote"] for s in segments)
        # plan 0006 J (A-18): the brief shows the span through `printable` (a control or BIDI character as U+FFFD), so a
        # text copied from the QUOTE line is compared as the worker saw it
        if text and et.Folded(printable(text)).ci != et.Folded(printable(extracted)).ci:
            raise Refused("a QUOTE claim's text is the located span; the given --text differs from it. Pass only "
                          f"--find (extracted: {extracted[:120]!r})")
        text = extracted
    if not text:
        raise Usage(f"{kind} claims need --text")
    return text


def _parse_gaps(gaps_in: list, n_segments: int) -> List[dict]:
    """One closed-vocabulary gap class per junction between consecutive segments."""
    items = [g if isinstance(g, dict) else {"class": g} for g in gaps_in]
    gaps = [{"class": str(parse_enum(GapClass, str(g.get("class")), "gap class")), "note": g.get("note")}
            for g in items]
    if n_segments >= 2 and len(gaps) != n_segments - 1:
        raise Usage(f"{n_segments} segments need {n_segments - 1} gap class(es) (one per junction: "
                    f"{[str(g) for g in GapClass]}); got {len(gaps)}")
    if n_segments < 2 and gaps:
        raise Usage("gap classes describe junctions between segments; this claim has fewer than 2 segments")
    return gaps


def _numeric_payload(reg: Registry, corpus: Corpus, spec: dict, sid: Optional[str], segments: List[dict]) -> dict:
    value = str(spec.get("value") or "").strip()
    if not value:
        raise Usage("NUMERIC claims need --value (the number as it must appear in the quote)")
    if not _value_in_quotes(value, segments):
        raise Refused(f"value {value!r} is not a whole token of the located quote(s); a number the tool cannot "
                      "find in the span is not a sourced number")
    return {"numeric": {"value": value}}


def _attribution_payload(reg: Registry, corpus: Corpus, spec: dict, sid: Optional[str],
                         segments: List[dict]) -> dict:
    name = str(spec.get("attributed_to") or "").strip()
    if not name:
        raise Usage("ATTRIBUTION claims need --attributed-to NAME")
    tier, hits = et.locate(name, corpus.select(ROLES, sid))
    whole = [h for h in hits if h.boundary_ok]
    if not whole:
        raise Refused(f"{name!r} does not locate in {sid[:8]}; an attribution to a name the source never "
                      "carries is refused")
    return {"attribution": {"name": name, "sid": sid, "tier": str(tier), "occurrences": len(whole)}}


def _count_payload(reg: Registry, corpus: Corpus, spec: dict, sid: Optional[str], segments: List[dict]) -> dict:
    needle = str(spec.get("needle") or "").strip()
    if not needle:
        raise Usage("COUNT claims need --needle")
    mode = parse_enum(CountMode, str(spec.get("mode") or "nocase"), "mode")
    return {"count": run_count(reg, corpus, needle, mode, sid)}


# The kind-specific payload each claim kind computes from its spec (kinds absent here carry none).
_KIND_PAYLOADS = {ClaimKind.NUMERIC: _numeric_payload, ClaimKind.ATTRIBUTION: _attribution_payload,
                  ClaimKind.COUNT: _count_payload}


def _check_premises(reg: Registry, kind: ClaimKind, premises: List[str]) -> None:
    if kind in PREMISE_KINDS and not premises:
        raise Usage(f"{kind} claims need at least one --premise claim id")
    for p in premises:
        reg.get_claim(p)


def _ancestor_chain(reg: Registry, cid: str) -> List[str]:
    """The claim and every declared predecessor above it, transitively (plan 0003 A12, T-0002-g-13)."""
    chain, frontier = [cid], [cid]
    while frontier:
        nxt = []
        for anc in frontier:
            for p in (reg.claims.get(anc, {}).get("lineage") or {}).get("predecessors") or []:
                if p not in chain:
                    chain.append(p)
                    nxt.append(p)
        frontier = nxt
    return chain


def _lineage(reg: Registry, kind: ClaimKind, text: str, successor_of: Optional[str]) -> List[str]:
    """The declared predecessors; a non-QUOTE near-copy of an undeclared retired claim is refused. The declared
    predecessor's whole ancestor chain is exempt (T-0002-g-13): a third-generation successor may carry the
    source's own wording that an earlier generation carried too."""
    predecessors = [successor_of] if successor_of else []
    for p in predecessors:
        reg.get_claim(p, active=False)
    exempt = {a for p in predecessors for a in _ancestor_chain(reg, p)}
    failed = (reg.flow.get("remediation") or {}).get("failed", {})
    candidates = {k: v for k, v in reg.claims.items() if v.get("status") == STATUS_RETIRED or k in failed}
    near = [c for c in lineage_matches(text, candidates) if c not in exempt]
    if near and kind != ClaimKind.QUOTE:
        raise Refused(f"text is a near-copy of retired or FAILED claim(s) {near}; declare --successor-of so the "
                      "lineage is kept (laundering a failed claim under a new id is refused)")
    return predecessors


def prepare_claim(reg: Registry, corpus: Corpus, spec: dict) -> dict:
    """Validate one claim spec against the corpus and the registry without mutating either.
    Every quote comes out of `select_span`; every rule violation is a Usage/Refused/SpanError."""
    if not isinstance(spec, dict):
        raise Usage("a claim spec must be an object")
    kind = parse_enum(ClaimKind, str(spec.get("kind", "")), "kind")
    sid_in = spec.get("sid")
    sid = corpus.resolve_sid(str(sid_in)) if sid_in else None
    finds = _str_list(spec, "find")
    occurrences = _occurrences(spec, len(finds))
    gaps_in = spec.get("gaps") or []
    if not isinstance(gaps_in, list):
        raise Usage("gaps must be a list")
    premises = _str_list(spec, "premises")
    origin = {"ask": spec.get("ask"), "sentences": parse_sentences(spec.get("sentences")), "phase": spec.get("phase")}
    round_no = spec.get("round")
    if round_no is not None and not isinstance(round_no, int):
        raise Usage("round must be an integer")

    segments = _build_segments(corpus, kind, sid, finds, occurrences, bool(spec.get("allow_fuzzy")))
    text = _claim_text(kind, (spec.get("text") or "").strip(), segments)
    gaps = _parse_gaps(gaps_in, len(segments))
    payloads: Dict[str, Optional[dict]] = {"numeric": None, "attribution": None, "count": None}
    handler = _KIND_PAYLOADS.get(kind)
    if handler is not None:
        payloads.update(handler(reg, corpus, spec, sid, segments))
    _check_premises(reg, kind, premises)
    predecessors = _lineage(reg, kind, text, spec.get("successor_of"))

    notes = [{"at": now(), "text": n} for n in _str_list(spec, "notes") if n.strip()]
    prepared = {
        "kind": str(kind), "text": text, "attributed_sid": sid, "origin": origin, "round": round_no,
        "segments": segments, "gaps": gaps, **payloads,
        "absence": None, "premises": premises, "grade": str(Grade.PENDING), "notes": notes,
        "lineage": {"predecessors": predecessors},
    }
    _lint(reg, corpus, spec, prepared)
    return prepared


def _lint(reg: Registry, corpus: Corpus, spec: dict, prepared: dict) -> None:
    """Plan 0003 C2/C3: the text-detectable error classes are refused at import unless the spec accepts the check by
    name (`lint_accept`); accepted hits are recorded on the claim (in its hash, shown on its card). A spec note that
    claims an absence needs `searched` to name a logged full-corpus search. A successor that still carries a word its
    predecessor's FAIL note quoted gets a lint note, never a refusal."""
    hits = lint.check_claim(reg, corpus, prepared)
    searched = reg.search_records(_str_list(spec, "searched"))
    search_ids = [r["id"] for r in searched]
    for n in prepared["notes"]:
        problem = lint.absence_note_problem(n["text"], searched, False)
        if problem:
            hits.append(lint.LintHit("absence-note", problem))
        if search_ids:
            n["searched"] = list(search_ids)
    accepted = lint.accepted(spec)
    refused = [h for h in hits if h.check not in accepted]
    if refused:
        raise Refused(lint.refusal_text(refused))
    if hits:
        prepared["lint_accept"] = lint.accept_record(hits, accepted)
    echo = lint.predecessor_echo(reg, spec.get("successor_of"), prepared["text"])
    if echo:
        prepared["notes"].append({"at": now(), "text": f"lint: {echo}"})


# --------------------------------------------------------------------------- absence and count runs


def _hit_row(corpus: Corpus, h: et.Hit, needle_kind: str) -> dict:
    raw = corpus.raw(h.sid)
    return {"key": hit_key(h.sid, h.start, h.end, h.needle), "sid": h.sid, "start": h.start, "end": h.end,
            "tier": str(h.tier), "variant": h.variant, "needle": h.needle, "needle_kind": needle_kind,
            "boundary_ok": h.boundary_ok, "text": raw[h.start:h.end],
            "before": raw[max(0, h.start - ABSENCE_CONTEXT):h.start], "after": raw[h.end:h.end + ABSENCE_CONTEXT]}


def run_absence(reg: Registry, corpus: Corpus, phrase: str, actor_needles: List[str],
                name_words: List[str], window: int = et.DEFAULT_WINDOW, pinned: bool = True) -> dict:
    """The full-corpus absence record for one proposition: the phrase with its auto-derived
    windows/halves, every actor needle with its own sub-needles, and name words (each a FULL-only
    needle). Every hit at every tier is stored, uncapped, with context. `pinned=False` only for
    `recheck corpus`, which runs against the new corpus before it re-pins."""
    if pinned:
        reg.check_corpus(corpus)
    docs = corpus.evidence_docs()
    if not docs:
        raise Refused("no evidence-role sources in the corpus; an absence over zero sources proves nothing")
    needles: List[dict] = []
    hits: List[dict] = []
    main = et.search(phrase, docs, window=window)
    needles += [{"text": n.text, "kind": str(n.kind), "source": "auto"} for n in main.needles]
    hits += [_hit_row(corpus, h, str(h.needle_kind)) for h in main.hits]
    for extra in actor_needles:
        res = et.search(extra, docs, window=window)
        needles += [{"text": n.text, "kind": str(n.kind), "source": "actor", "testability": str(res.testability)}
                    for n in res.needles]
        hits += [_hit_row(corpus, h, "ACTOR-" + str(h.needle_kind)) for h in res.hits]
    name_hits = 0
    for word in name_words:
        res = et.search(word, docs, window=window, sub_needles=False, fuzzy=False)
        needles.append({"text": word, "kind": "NAME-WORD", "source": "name-word",
                        "hits": len(res.hits), "sources": len({h.sid for h in res.hits})})
        name_hits += len(res.hits)
    uniq = et.unique_by(hits, lambda h: h["key"])
    uniq.sort(key=lambda h: (h["sid"], h["start"]))
    record = {
        "at": now(), "phrase": phrase, "window": window, "testability": str(main.testability),
        "full_scope": True, "roles": ["evidence"], "sources_searched": len(docs),
        "excluded_sids": sorted(s for s, r in corpus.roles().items() if r == "excluded"),
        "subject_sids": sorted(s for s, r in corpus.roles().items() if r == "subject"),
        "corpus": corpus.provenance(), "needles": needles, "hits": uniq, "dispositions": {},
        "totals": {"hits": len(uniq), "sources": len({h["sid"] for h in uniq}),
                   "by_tier": {str(t): sum(1 for h in uniq if h["tier"] == t) for t in et.TIERS}},
        "name_words": name_words, "name_words_present": name_hits > 0, "actor_needles": list(actor_needles),
    }
    record["result"] = str(absence_result(record))
    return record


def run_count(reg: Registry, corpus: Corpus, needle: str, mode: CountMode, sid: Optional[str] = None,
              pinned: bool = True) -> dict:
    """Occurrences of a needle per source: case-sensitive on the norm form, or case-insensitive on
    the ci form. Whole-word and sub-word occurrences are both counted (a count is a count); the
    whole-word subtotal is reported alongside."""
    if pinned:
        reg.check_corpus(corpus)
    nd = et.Folded(needle)
    if not nd.squeezed:
        raise Usage("--needle must contain a letter or digit")
    docs = corpus.select(ROLES, sid) if sid else corpus.evidence_docs()
    per_sid: Dict[str, int] = {}
    whole: Dict[str, int] = {}
    for s in sorted(docs):
        doc = docs[s]
        hay, nee, form = (doc.norm, nd.norm, "norm") if mode == CountMode.CASE else (doc.ci, nd.ci, "ci")
        positions = list(et.find_all(hay, nee))
        if positions:
            per_sid[s] = len(positions)
            whole[s] = sum(1 for j in positions
                           if doc.boundary_ok(*doc.raw_span(form, j, len(nee)), nee))
    return {"needle": needle, "mode": str(mode), "scope": sid or "evidence", "sources_searched": len(docs),
            "per_sid": per_sid, "total": sum(per_sid.values()), "whole_word_total": sum(whole.values()),
            "sources_with_hits": len(per_sid), "corpus": corpus.provenance(), "at": now()}

