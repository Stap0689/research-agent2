#!/usr/bin/env python3
"""evidence_schema.py -- the evidence registry's vocabularies and hash contract (plan 0002 Phase B1,
split out of evidence_store in Phase C, T-0002-b-7).

Closed vocabularies as `str` Enums, and the canonical payload and content hash of every item kind.
It depends only on `evidence_text` and `evidence_io`, so a hook can recompute or verify an item hash
without loading a corpus.

Design rules (plan section 3, "Decided design"):
  * the hash covers kind, norm(text), attributed source, origin, norm(quote) per segment, gap
    classes, numeric/attribution/count/absence payloads, premises [id, hash] and grade; never
    offsets, find phrases, scores, notes, timestamps, lock or history;
  * findings hash their supports' [id, hash] (Merkle), so a changed claim unlocks only the
    findings that depend on it;
  * (v3, plan 0003 A2) a dependent stores each premise's CONTENT hash (`claim_content_hash`: the payload
    without grade and premises), so a premise's regrade moves no dependent hash, while a premise's retire
    (status is content) still does. Every payload takes the registry's hash version: a v2 registry is read
    with v2 payloads and never rewritten.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Type

import evidence_text as et
from evidence_io import Usage, canonical_hash, canonical_json, sha256_text

# v3 (2026-10-28, plan 0003 A2): premises by content hash; lead retirement and lineage enter the hash.
# v2 (2026-10-26): status, retirement reason and predecessors enter the hash. A registry without a `hash_v` field is
# v2 (every registry before plan 0003).
HASH_V = 3
LEGACY_HASH_V = 2
CONTENT_EXCLUDED = ("grade", "premises")   # what a claim's content hash leaves out of its payload


def parse_enum(cls: Type[et.StrEnum], value: str, what: str) -> et.StrEnum:
    """A closed-vocabulary CLI value, or Usage (exit 1) naming the allowed values."""
    try:
        return cls.parse(value, what)
    except ValueError as exc:
        raise Usage(str(exc)) from None


class ClaimKind(et.StrEnum):
    QUOTE = "QUOTE"
    ASSERTION = "ASSERTION"
    NUMERIC = "NUMERIC"
    ATTRIBUTION = "ATTRIBUTION"
    COUNT = "COUNT"
    ABSENCE = "ABSENCE"
    INFERENCE = "INFERENCE"
    SYNTHESIS = "SYNTHESIS"


SEGMENT_KINDS = (ClaimKind.QUOTE, ClaimKind.ASSERTION, ClaimKind.NUMERIC, ClaimKind.ATTRIBUTION)
PREMISE_KINDS = (ClaimKind.INFERENCE, ClaimKind.SYNTHESIS)


class Grade(et.StrEnum):
    SUPPORTED = "SUPPORTED"
    SUPPORTED_PARAPHRASE = "SUPPORTED-PARAPHRASE"
    OVERSTATED = "OVERSTATED"
    MISATTRIBUTED = "MISATTRIBUTED"
    CONTRADICTED = "CONTRADICTED"
    ABSENT = "ABSENT"
    FABRICATED = "FABRICATED"
    MODEL_INFERENCE = "MODEL-INFERENCE"
    INFERENCE_SOUND = "INFERENCE-SOUND"
    INFERENCE_UNSOUND = "INFERENCE-UNSOUND"
    UNTESTABLE = "UNTESTABLE"
    PENDING = "PENDING"


SEGMENT_GRADES = (Grade.SUPPORTED, Grade.SUPPORTED_PARAPHRASE, Grade.OVERSTATED, Grade.MISATTRIBUTED,
                  Grade.CONTRADICTED)
ABSENCE_GRADES = (Grade.ABSENT, Grade.FABRICATED)
INFERENCE_GRADES = (Grade.MODEL_INFERENCE, Grade.INFERENCE_SOUND, Grade.INFERENCE_UNSOUND)
ANY_GRADES = (Grade.UNTESTABLE, Grade.PENDING)


class GapClass(et.StrEnum):
    RUNNING_HEADER = "running-header"
    FOOTNOTE = "footnote"
    FIGURE = "figure"
    OTHER = "other"


class FindingKind(et.StrEnum):
    FINDING = "FINDING"
    INFERENCE = "INFERENCE"
    ABSENCE = "ABSENCE"


class FindingTier(et.StrEnum):
    T1 = "T1"
    T2 = "T2"
    T2_CEILING = "T2-CEILING"
    INFERENCE = "INFERENCE"
    UNSUPPORTED = "UNSUPPORTED"


class LeadDisposition(et.StrEnum):
    OPEN = "OPEN"
    CHASED = "CHASED"
    BOUNDED = "BOUNDED"
    BOUNDARY = "BOUNDARY"
    DEFERRED = "DEFERRED"
    OUT_OF_SCOPE = "OUT-OF-SCOPE"


class HitDisposition(et.StrEnum):
    NOT_THE_PROPOSITION = "NOT-THE-PROPOSITION"
    BOILERPLATE = "BOILERPLATE"
    SAME_SOURCE_RESTATEMENT = "SAME-SOURCE-RESTATEMENT"
    SUPPORTS = "SUPPORTS"
    OTHER = "OTHER"


class AbsenceResult(et.StrEnum):
    ABSENT = "ABSENT"
    HITS = "HITS"
    HITS_DISPOSED = "HITS-DISPOSED"
    SUPPORTED_HIT = "SUPPORTED-HIT"
    NOT_GRADABLE = "NOT_GRADABLE"


class CountMode(et.StrEnum):
    CASE = "case"
    NOCASE = "nocase"


STATUS_ACTIVE, STATUS_RETIRED = "ACTIVE", "RETIRED"
ID_RE = re.compile(r"[CFLA][0-9]{1,6}")
# The one list of item kinds (T-0002-c-15): id prefix -> registry map, (kind, map) pairs, map -> kind, and the
# kinds a witness lock can rest on (an ask's hash is corpus-independent, so a recheck never moves it).
ITEM_MAPS = {"C": "claims", "F": "findings", "L": "leads", "A": "asks"}
ITEM_KINDS = (("claim", "claims"), ("finding", "findings"), ("lead", "leads"), ("ask", "asks"))
KIND_OF_KEY = {key: kind for kind, key in ITEM_KINDS}
LOCKABLE_KINDS = ("claim", "finding", "lead")


# --------------------------------------------------------------------------- hashing


def _norm(text: Optional[str]) -> Optional[str]:
    return None if text is None else et.norm(text)


def weakest_tier(c: dict) -> Optional[str]:
    """A claim's match tier is its weakest segment (one NORMALIZED segment makes the quote
    OCR-dependent); None for a claim with no segments."""
    segs = c.get("segments", [])
    if not segs:
        return None
    return str(max((s["tier"] for s in segs), key=lambda t: et.TIER_RANK[t]))


def claim_payload(c: dict, v: int = HASH_V) -> dict:
    """The hash contract of a claim (plan section 3): kind, norm(text), attributed source, origin,
    norm(quote) per segment, gap classes, numeric/attribution/count/absence payloads, premises
    [id, hash], grade, and (v2) status, retirement reason and predecessors. Never offsets, find
    phrases, scores, notes, timestamps, lock or history. `premises` serializes what the dependent
    stored (`premise_hashes`): full hashes on a v2 registry, content hashes on v3 (`premise_ref_hash`)."""
    absence = c.get("absence")
    absence_p = None
    if absence:
        absence_p = {
            "phrase": _norm(absence.get("phrase")),
            "needles": sorted((n["kind"], _norm(n["text"])) for n in absence.get("needles", [])),
            "result": absence.get("result"),
            "dispositions": {k: v.get("disposition") for k, v in sorted(absence.get("dispositions", {}).items())},
            "corpus": absence.get("corpus", {}).get("stable_content_sha"),
        }
    count = c.get("count")
    count_p = None
    if count:
        count_p = {"needle": _norm(count.get("needle")), "mode": count.get("mode"), "total": count.get("total"),
                   "per_sid": dict(sorted(count.get("per_sid", {}).items())),
                   "corpus": count.get("corpus", {}).get("stable_content_sha")}
    p = {
        "v": v,
        "kind": c["kind"],
        "text": _norm(c.get("text")),
        "attributed_sid": c.get("attributed_sid"),
        "origin": {"ask": (c.get("origin") or {}).get("ask"),
                   "sentences": sorted((c.get("origin") or {}).get("sentences") or []),
                   "phase": (c.get("origin") or {}).get("phase")},
        "segments": [{"sid": s["sid"], "quote": _norm(s["quote"])} for s in c.get("segments", [])],
        "gaps": [g["class"] for g in c.get("gaps", [])],
        "numeric": c.get("numeric"),
        "attribution": ({"name": _norm(c["attribution"].get("name")), "sid": c["attribution"].get("sid")}
                        if c.get("attribution") else None),
        "count": count_p,
        "absence": absence_p,
        "premises": sorted([p, h] for p, h in (c.get("premise_hashes") or {}).items()),
        "grade": c.get("grade"),
        "status": c.get("status"),
        "retired": (c.get("retired") or {}).get("reason"),
        "predecessors": sorted((c.get("lineage") or {}).get("predecessors") or []),
    }
    if c.get("lint_accept"):
        # Plan 0003 C2: the lint checks the actor overrode at import (names only) are part of what the witness judges;
        # the key enters the payload only when present, so every claim hashed before C hashes unchanged.
        p["lint_accept"] = sorted(c["lint_accept"])
    return p


def claim_hash(c: dict, v: int = HASH_V) -> str:
    """Canonical hash of `claim_payload(c, v)` under hash contract v."""
    return canonical_hash(claim_payload(c, v))


def claim_content_hash(c: dict, v: int = HASH_V) -> str:
    """A claim's identity plus text, spans, payloads, origin, status and lineage: `claim_payload` without its
    grade and premises (plan 0003 D2). Two uses: what a dependent stores for this claim as a premise (so a
    regrade moves no dependent), and half of the CONTESTED key (with the grade) that tells a contradicting
    FAIL from a FAIL on changed content."""
    p = claim_payload(c, v)
    for key in CONTENT_EXCLUDED:
        p.pop(key, None)
    return canonical_hash(p)


def premise_ref_hash(c: dict, v: int = HASH_V) -> str:
    """What a dependent records for premise `c`: its content hash on v3, its full hash on a v2 registry."""
    return claim_content_hash(c, v) if v >= 3 else claim_hash(c, v)


def finding_payload(f: dict, claims: Dict[str, dict], v: int = HASH_V) -> dict:
    """Merkle over the supports' and againsts' [id, hash] plus kind, norm(text), load_bearing,
    norm(cap) and status: a changed claim moves only the findings that depend on it. The supports' FULL
    hashes on every version: a support's grade decides the finding's computed tier, which the witness judged."""
    def pairs(ids: List[str]) -> List[List[str]]:
        return sorted([i, claims[i]["hash"]] for i in ids if i in claims)
    p = {"v": v, "kind": f["kind"], "text": _norm(f.get("text")), "supports": pairs(f.get("supports", [])),
         "against": pairs(f.get("against", [])), "load_bearing": bool(f.get("load_bearing")),
         "cap": _norm(f.get("cap")), "status": f.get("status")}
    # Plan 0004 A3 (finding lifecycle): the phase a finding was made in, the findings it continues and its retirement
    # enter the payload only when present, so every finding hashed before A3 hashes unchanged.
    if f.get("phase"):
        p["phase"] = f["phase"]
    preds = (f.get("lineage") or {}).get("predecessors")
    if preds:
        p["predecessors"] = sorted(preds)
    if f.get("retired"):
        p["retired"] = {"reason": f["retired"].get("reason"), "successors": sorted(f["retired"].get("successors") or [])}
    return p


def finding_hash(f: dict, claims: Dict[str, dict], v: int = HASH_V) -> str:
    """Canonical hash of `finding_payload(f, claims, v)` under hash contract v."""
    return canonical_hash(finding_payload(f, claims, v))


def lead_payload(ld: dict, v: int = HASH_V) -> dict:
    """norm(text), the disposition (caps and reasons normalized) and status; (v3) the retirement reason and the
    predecessors, so a lead can be retired for a successor the way a claim is (plan 0003 A12)."""
    d = ld.get("disposition") or {}
    p = {"v": v, "text": _norm(ld.get("text")), "status": ld.get("status"),
         "disposition": {k: (_norm(val) if isinstance(val, str) and k in ("cap", "reason") else val)
                         for k, val in sorted(d.items())}}
    if v >= 3:
        p["retired"] = (ld.get("retired") or {}).get("reason")
        p["predecessors"] = sorted((ld.get("lineage") or {}).get("predecessors") or [])
    return p


def lead_hash(ld: dict, v: int = HASH_V) -> str:
    """Canonical hash of `lead_payload(ld, v)` under hash contract v."""
    return canonical_hash(lead_payload(ld, v))


EVAL_FIELDS = ("sufficiency", "grounding", "thin_spots", "contradiction", "phase_fit")   # methodology SKILL.md 3
EVAL_TEXT_FIELDS = tuple(k for k in EVAL_FIELDS if k != "thin_spots")                  # the free-text checks (capped)


def eval_payload(e: dict) -> dict:
    """The hashed form of an ask's recorded bidirectional eval (plan 0003 B1): the five fields, text normalized,
    thin spots sorted; never its timestamp nor who recorded it (`by`). Plan 0006: the misreadings an ASK worker named
    (sentence, problem, locating segments) enter the payload only when present, the `probe` pattern, so every eval
    hashed before plan 0006 hashes unchanged; a hand edit to a misreading fails integrity and the round sample
    audits them."""
    p = {"sufficiency": _norm(e.get("sufficiency")), "grounding": _norm(e.get("grounding")),
         "thin_spots": sorted(e.get("thin_spots") or []), "contradiction": _norm(e.get("contradiction")),
         "phase_fit": e.get("phase_fit")}
    if e.get("misreadings"):
        p["misreadings"] = sorted((misreading_payload(mr) for mr in e["misreadings"] if isinstance(mr, dict)),
                                  key=canonical_json)
    return p


def misreading_payload(mr: dict) -> dict:
    """The hashed form of one misreading: the sentence number, the normalized problem text and the (sid, normalized
    find) of every segment that locates it. Every field is coerced so that a hand-edited record (a null sid, a string
    in place of a segment) recomputes to a different hash and surfaces as an integrity problem, never as a traceback
    inside `verify_integrity` (pyreview 0006 A Correctness)."""
    segments = ((mr.get("evidence") or {}).get("segments") or [])
    if not isinstance(segments, list):
        segments = []
    return {"sentence": mr.get("sentence") if isinstance(mr.get("sentence"), int) else None,
            "problem": _norm(str(mr.get("problem") or "")),
            "segments": sorted([str(s.get("sid") or ""), _norm(str(s.get("find") or ""))]
                               for s in segments if isinstance(s, dict))}


def ask_payload(a: dict, v: int = HASH_V) -> dict:
    """An ask: its round and phase, the question and answer text it holds (sha of each, plus the sha of
    the answer file it came from), the computed sentence list, the sentence skips a registry from before plan
    0003 B recorded, and (once recorded) the bidirectional eval. A hand-edited answer, question or eval therefore
    fails integrity, and a changed eval moves the hash, so the ask is judged again. The `eval` key enters the
    payload only when an eval exists: every ask hashed before B hashes unchanged."""
    p = {"v": v, "round": a.get("round"), "phase": a.get("phase"), "answer_sha": a.get("answer_sha"),
         "answer": sha256_text(a.get("answer") or ""), "question": _norm(a.get("question")),
         "sentences": canonical_hash(a.get("sentences") or []), "n": len(a.get("sentences") or []),
         "skips": sorted([int(n), s.get("class"), _norm(s.get("note"))] for n, s in (a.get("skips") or {}).items()),
         "status": a.get("status")}
    if a.get("eval") is not None:
        p["eval"] = eval_payload(a["eval"])
    if a.get("probe"):                     # plan 0005 B8: the probe tag is set at `ask` time and enters the hash
        p["probe"] = a["probe"]
    return p


def ask_hash(a: dict, v: int = HASH_V) -> str:
    """Canonical hash of `ask_payload(a, v)` under hash contract v."""
    return canonical_hash(ask_payload(a, v))


def is_locked(item: dict) -> bool:
    """Locked means a witness PASSed exactly this content: the lock's hash is the item's hash. A lock
    left over from an earlier hash is not a lock (the item re-enters the next scope)."""
    lock = item.get("lock")
    return isinstance(lock, dict) and bool(lock.get("locked_hash")) and lock.get("locked_hash") == item.get("hash")


def hit_key(sid: str, start: int, end: int, needle: str) -> str:
    return sha256_text(canonical_json([sid, start, end, needle]))[:16]



def absence_result(record: dict) -> AbsenceResult:
    """Derived from the stored hits and dispositions, never typed."""
    if record.get("testability") != et.Testability.TESTABLE or record.get("window") != et.DEFAULT_WINDOW \
            or not record.get("full_scope"):
        return AbsenceResult.NOT_GRADABLE
    hits = record.get("hits", [])
    if not hits:
        return AbsenceResult.ABSENT
    disp = record.get("dispositions", {})
    if any(disp.get(h["key"], {}).get("disposition") == HitDisposition.SUPPORTS for h in hits):
        return AbsenceResult.SUPPORTED_HIT
    if all(h["key"] in disp for h in hits):
        return AbsenceResult.HITS_DISPOSED
    return AbsenceResult.HITS


