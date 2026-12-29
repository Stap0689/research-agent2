#!/usr/bin/env python3
"""evidence_text.py -- the one text matcher for research-agent2 evidence (plan 0002 Phase A).

Replaces two earlier standalone checkers (frozen; their logic is ported, the
files are never moved). It fixes their measured defects:

  * quotecheck returned only the strict tier when any strict hit existed, then printed 3 files,
    so a hit in a 4th source (Chen et al, ccedcc56) was invisible. Here every span at every tier
    is returned and totals are always computed. Nothing is capped.
  * absence-check mapped each raw character to ONE folded index, so a length-changing fold
    shifted every later offset (offset drift). Here every folded character carries its own raw
    offset.
  * absence-check graded ABSENT on an empty corpus. Corpus validation lives in evidence.py and
    refuses before any search runs (exit 3).
  * The 3-char-prefix proximity stage is dropped: it matched almost anything.

Three forms of one raw text, each with a per-character map back to raw offsets:
  norm     fold + whitespace collapse (case kept)        -- the hash form (Phase B)
  ci       norm, lowercased                              -- EXACT tier
  squeezed ci with everything except letters/digits gone -- NORMALIZED tier (OCR spacing, hyphen
                                                            splits, punctuation damage)
FUZZY compares squeezed forms with 5-gram shingle voting plus a difflib score.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from array import array
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple


class StrEnum(str, Enum):
    """A str-valued Enum whose str() and format() give the bare value on every interpreter
    (3.9 and 3.11+ differ for mixed-in enums). Members compare and hash as their values, so a
    persisted string looks the member up again in a dict keyed by members.

    Not `enum.StrEnum` (3.11+): that class has no `parse`, hashes by value only incidentally, and
    is unavailable on the 3.9 interpreter the hooks run."""

    def __str__(self) -> str:
        return str(self.value)

    def __format__(self, spec: str) -> str:
        return format(str(self.value), spec)

    def __hash__(self) -> int:
        return hash(str(self.value))

    @classmethod
    def parse(cls, value: str, what: str = "value") -> StrEnum:
        try:
            return cls(value)
        except ValueError:
            raise ValueError(f"{what} {value!r} is not one of {[m.value for m in cls]}") from None


class Tier(StrEnum):
    EXACT = "EXACT"
    NORMALIZED = "NORMALIZED"
    FUZZY = "FUZZY"


class NeedleKind(StrEnum):
    FULL = "FULL"
    WINDOW = "WINDOW"
    HALF = "HALF"


class Testability(StrEnum):
    TESTABLE = "TESTABLE"
    WEAK = "WEAK"
    UNTESTABLE = "UNTESTABLE"


TIERS = tuple(Tier)
TIER_RANK = {t: i for i, t in enumerate(TIERS)}      # EXACT < NORMALIZED < FUZZY; the one tier ordering
NEEDLE_KINDS = tuple(NeedleKind)
TESTABILITY = tuple(Testability)

# Explicit folds, built from codepoints so this source stays pure ASCII (no invisible literals).
# NFKC already folds most ligatures; they are listed so behaviour does not depend on the Unicode
# database version, and because U+FB05 / U+FB06 must fold to "st" everywhere.
_FOLD_POINTS = (
    # ligatures
    (0xFB00, "ff"), (0xFB01, "fi"), (0xFB02, "fl"), (0xFB03, "ffi"), (0xFB04, "ffl"),
    (0xFB05, "st"), (0xFB06, "st"),
    (0x00E6, "ae"), (0x00C6, "AE"), (0x0153, "oe"), (0x0152, "OE"),
    # single quotes and primes
    (0x2018, "'"), (0x2019, "'"), (0x201A, "'"), (0x201B, "'"), (0x2032, "'"),
    # double quotes, double prime, guillemets
    (0x201C, '"'), (0x201D, '"'), (0x201E, '"'), (0x201F, '"'), (0x2033, '"'),
    (0x00AB, '"'), (0x00BB, '"'),
    # hyphens, dashes, minus
    (0x2010, "-"), (0x2011, "-"), (0x2012, "-"), (0x2013, "-"), (0x2014, "-"), (0x2015, "-"),
    (0x2212, "-"),
    # NBSP and other fixed-width spaces
    (0x00A0, " "), (0x2007, " "), (0x2009, " "), (0x200A, " "), (0x202F, " "), (0x3000, " "),
    # soft hyphen, horizontal ellipsis
    (0x00AD, ""), (0x2026, "..."),
)
FOLD_MAP: Dict[str, str] = {chr(cp): rep for cp, rep in _FOLD_POINTS}

FUZZY_MIN_SQUEEZED = 24     # shorter needles are never fuzzy-matched (too many chance alignments)
FUZZY_THRESHOLD = 0.85
FUZZY_SHINGLE = 5
FUZZY_STRIDE = 2            # every other shingle of the needle is voted
FUZZY_BUCKET = 8            # candidate alignments are grouped into buckets this wide
FUZZY_MIN_VOTES = 3
FUZZY_MIN_VOTE_FRACTION = 0.3
MIN_TESTABLE_SQUEEZED = 6   # a needle that squeezes shorter than this cannot test absence
DEFAULT_WINDOW = 4
MIN_WINDOW, MAX_WINDOW = 3, 6   # the only window sizes under which an absence may be graded
MIN_HALF_WORDS = 5

# Offsets are stored in 4-byte unsigned arrays (sources are far below 4 GB). 'I' is 4 bytes on
# every platform CPython supports; the assertion documents the assumption.
_IDX_TYPE = "I"
assert array(_IDX_TYPE).itemsize >= 4


def fold_char(ch: str) -> str:
    """One raw character -> its folded form (possibly empty, possibly several characters)."""
    mapped = FOLD_MAP.get(ch)
    if mapped is not None:
        return mapped
    cat = unicodedata.category(ch)
    if cat == "Cc":
        return " " if ch in "\t\n\r\x0b\x0c" else ""   # NUL and other control characters removed
    if cat == "Cf":
        return ""                                      # zero-width, BOM, bidi controls
    if cat in ("Zs", "Zl", "Zp"):
        return " "
    out = unicodedata.normalize("NFKC", ch)
    if len(out) == 1 and out == ch:
        return out
    return "".join(FOLD_MAP.get(c, c) for c in out)


def _squeeze_char(ch: str) -> str:
    """Letters and digits only. NFD first, so a precomposed accent squeezes like a decomposed one
    (the combining mark itself is not alnum and drops out)."""
    return "".join(c for c in unicodedata.normalize("NFD", ch) if c.isalnum())


_ENTRY_CACHE: Dict[str, Tuple[Tuple[str, bool, str, str], ...]] = {}
# ASCII letter/digit runs and ASCII whitespace runs take a fast path; every other character is
# folded one at a time through a cache.
_TOKEN = re.compile(r"[A-Za-z0-9]+|[ \t\n\r]+|.", re.DOTALL)
_HAS_ALNUM = re.compile(r"[^\W_]")


def _char_entry(ch: str) -> Tuple[Tuple[str, bool, str, str], ...]:
    """(folded char, is_space, lowercased, squeezed-of-lowercased) for each char ch folds to."""
    entry = _ENTRY_CACHE.get(ch)
    if entry is None:
        entry = tuple((c, c.isspace(), c.lower(), "".join(map(_squeeze_char, c.lower())))
                      for c in fold_char(ch))
        _ENTRY_CACHE[ch] = entry
    return entry


def has_alnum(text: str) -> bool:
    """True when the text holds at least one letter or digit (a corpus source with none is
    unsearchable and must not count toward an absence)."""
    return _HAS_ALNUM.search(text) is not None


@dataclass
class Folded:
    """A raw text with its three comparison forms (norm, ci, squeezed).

    Each form has an offset map (an array of raw indices, one per form character), so a match in
    any form maps back to an exact raw span through raw_span(). Building one costs about 250 ms per
    million characters (measured 2026-10-30 on 3.9.6, 216 ms on 3.14; pyreview Phase C corrected the
    earlier "40 ms per MB" figure); evidence.py folds sources lazily for that reason.
    """

    raw: str
    norm: str = ""
    norm_idx: array = field(default_factory=lambda: array(_IDX_TYPE))
    ci: str = ""
    ci_idx: array = field(default_factory=lambda: array(_IDX_TYPE))
    squeezed: str = ""
    squeezed_idx: array = field(default_factory=lambda: array(_IDX_TYPE))

    def __post_init__(self) -> None:
        norm_parts: List[str] = []
        ci_parts: List[str] = []
        sq_parts: List[str] = []
        norm_idx, sq_idx = array(_IDX_TYPE), array(_IDX_TYPE)
        # ci_idx equals norm_idx until a lowercase changes length (e.g. U+0130 -> 2 chars); the
        # separate array is only materialized from that point on.
        ci_idx: Optional[array] = None
        prev_space = True

        def emit_space(pos: int) -> None:
            norm_parts.append(" ")
            norm_idx.append(pos)
            ci_parts.append(" ")
            if ci_idx is not None:
                ci_idx.append(pos)

        for m in _TOKEN.finditer(self.raw):
            s = m.start()
            tok = m.group()
            c0 = tok[0]
            if c0 < "\x80" and c0.isalnum():
                span = range(s, m.end())
                low = tok.lower()
                norm_parts.append(tok)
                norm_idx.extend(span)
                ci_parts.append(low)
                if ci_idx is not None:
                    ci_idx.extend(span)
                sq_parts.append(low)
                sq_idx.extend(span)
                prev_space = False
                continue
            if c0 in " \t\n\r":
                if not prev_space:
                    emit_space(s)
                    prev_space = True
                continue
            for c, is_space, low, sq in _char_entry(c0):
                if is_space:
                    if not prev_space:
                        emit_space(s)
                        prev_space = True
                    continue
                norm_parts.append(c)
                norm_idx.append(s)
                ci_parts.append(low)
                if ci_idx is None and len(low) != 1:
                    ci_idx = array(_IDX_TYPE, norm_idx[:-1])
                if ci_idx is not None:
                    ci_idx.extend([s] * len(low))
                if sq:
                    sq_parts.append(sq)
                    sq_idx.extend([s] * len(sq))
                prev_space = False
        if norm_parts and norm_parts[-1] == " ":
            norm_parts.pop()
            norm_idx.pop()
            ci_parts.pop()
            if ci_idx is not None:
                ci_idx.pop()
        self.norm, self.norm_idx = "".join(norm_parts), norm_idx
        self.ci, self.ci_idx = "".join(ci_parts), (norm_idx if ci_idx is None else ci_idx)
        self.squeezed, self.squeezed_idx = "".join(sq_parts), sq_idx

    def raw_span(self, form: str, start: int, length: int) -> Tuple[int, int]:
        """Map [start, start+length) in a comparison form back to a raw [start, end)."""
        idx = {"norm": self.norm_idx, "ci": self.ci_idx, "squeezed": self.squeezed_idx}[form]
        if length <= 0 or start < 0 or start + length > len(idx):
            raise ValueError(f"span {start}+{length} outside the {form} form ({len(idx)} chars)")
        return idx[start], idx[start + length - 1] + 1

    def boundary_ok(self, start: int, end: int, needle_ci: str) -> bool:
        """True unless the needle begins or ends with a letter/digit that continues a word in the
        raw text ("1.4" inside "1.49", "the cat" inside "breathe catalog")."""
        if needle_ci and needle_ci[0].isalnum() and start > 0 and self.raw[start - 1].isalnum():
            return False
        if needle_ci and needle_ci[-1].isalnum() and end < len(self.raw) and self.raw[end].isalnum():
            return False
        return True


def norm(text: str) -> str:
    """The hash form: fold + whitespace collapse. Case, digits and punctuation are kept."""
    return Folded(text).norm


def squeeze(text: str) -> str:
    """Letters and digits only, folded and lowercased: the NORMALIZED comparison form."""
    return Folded(text).squeezed


# --------------------------------------------------------------------------- needles


def variants(phrase: str) -> Dict[str, str]:
    """Squeezed needle variants for OCR damage, keyed by variant name; 'base' is the plain form.

    Ported from absence-check.variants(): a dropped 'h' after a word-initial T, and collapsed
    ligatures (Heuer 010e4597 stores 'difcult' 72 times). The substitutions run on the folded
    forms, so a phrase pasted with a real ligature character gets the same variants as one typed
    with plain letters. Variants shorter than MIN_TESTABLE_SQUEEZED are dropped.
    """
    f = Folded(phrase)
    base = f.squeezed
    out = {"base": base}
    candidates = (
        ("Th>T", re.sub(r"\bTh", "T", f.norm)),
        ("fi>f", re.sub(r"fi", "f", f.ci)),
        ("fl>f", re.sub(r"fl", "f", f.ci)),
        ("ffi|ffl|ff>f", re.sub(r"ffi|ffl|ff", "f", f.ci)),
        ("lig-all>f", re.sub(r"ffi|ffl|ff|fi|fl", "f", f.ci)),
    )
    for name, text in candidates:
        v = squeeze(text)
        if v != base and len(v) >= MIN_TESTABLE_SQUEEZED and v not in out.values():
            out[name] = v
    return out


def _words(phrase: str) -> List[str]:
    return re.findall(r"\S+", phrase)


def windows(phrase: str, n: int = DEFAULT_WINDOW) -> List[str]:
    """Every run of n consecutive words; empty when the phrase has n words or fewer."""
    if n < 1:
        raise ValueError(f"window must be at least 1, got {n}")
    words = _words(phrase)
    if len(words) <= n:
        return []
    return [" ".join(words[i:i + n]) for i in range(len(words) - n + 1)]


def halves(phrase: str) -> List[str]:
    """The two word-halves of a phrase of MIN_HALF_WORDS or more words, else empty."""
    words = _words(phrase)
    if len(words) < MIN_HALF_WORDS:
        return []
    mid = len(words) // 2
    return [" ".join(words[:mid]), " ".join(words[mid:])]


@dataclass(frozen=True)
class Needle:
    """One phrase to match. kind is FULL (the phrase itself), WINDOW or HALF (sub-needles derived
    for the absence test; a hit on any of them blocks an ABSENT grade)."""

    kind: str
    text: str


def unique_by(items: Iterable, key: Callable) -> list:
    """First-wins deduplication by key (a dict comprehension would keep the last duplicate)."""
    seen = set()
    out = []
    for item in items:
        k = key(item)
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def derive_needles(phrase: str, window: int = DEFAULT_WINDOW) -> List[Needle]:
    """The FULL needle plus its windows and halves, deduplicated by squeezed form."""
    out = [Needle(NeedleKind.FULL, phrase)]
    out += [Needle(NeedleKind.WINDOW, w) for w in windows(phrase, window)]
    out += [Needle(NeedleKind.HALF, h) for h in halves(phrase)]
    return unique_by(out, lambda nd: squeeze(nd.text))


def _gap_covered(words: List[str], gap: int, window: int) -> bool:
    """A word gap (between words gap-1 and gap) is covered when some testable sub-needle lies
    wholly on one side of it, so damage inside that gap cannot hide the whole phrase."""
    n = len(words)
    spans = [(i, i + window) for i in range(n - window + 1)] if n > window else []
    if n >= MIN_HALF_WORDS:
        spans += [(0, n // 2), (n // 2, n)]
    return any((b <= gap or a >= gap) and len(squeeze(" ".join(words[a:b]))) >= MIN_TESTABLE_SQUEEZED
               for a, b in spans)


def testability(phrase: str, window: int = DEFAULT_WINDOW) -> str:
    """TESTABLE when the needle squeezes to MIN_TESTABLE_SQUEEZED+ chars and every interior word
    gap is covered by a sub-needle on one side (see _gap_covered). WEAK when only the single
    substring test exists or some gap is uncovered (a miss is then not an absence). UNTESTABLE
    when the needle is too short to test at all."""
    if len(squeeze(phrase)) < MIN_TESTABLE_SQUEEZED:
        return Testability.UNTESTABLE
    words = _words(phrase)
    if len(words) < 2 or not (windows(phrase, window) or halves(phrase)):
        return Testability.WEAK
    if all(_gap_covered(words, g, window) for g in range(1, len(words))):
        return Testability.TESTABLE
    return Testability.WEAK


@dataclass(frozen=True)
class PreparedNeedle:
    """A Needle folded once, so matching across many documents never re-folds it."""

    needle: Needle
    ci: str
    norm: str
    variants: Dict[str, str]
    squeezed: str

    @property
    def kind(self) -> str:
        return self.needle.kind

    @property
    def text(self) -> str:
        return self.needle.text


def prepare(nd: Needle) -> PreparedNeedle:
    f = Folded(nd.text)
    return PreparedNeedle(nd, f.ci, f.norm, variants(nd.text), f.squeezed)


# --------------------------------------------------------------------------- matching


@dataclass
class Hit:
    """One span of one needle in one source.

    start/end are RAW offsets into the source text (raw[start:end] is the matched text).
    tier is EXACT (case-insensitive folded match), NORMALIZED (letters/digits only, with
    `variant` naming the OCR variant that matched) or FUZZY (shingle-voted, `score` in [0, 1]).
    case_exact is True when an EXACT hit also matches case for case. boundary_ok is False when
    the match continues a word on either side (a substring of a longer token).
    """

    sid: str
    tier: str
    needle_kind: str
    needle: str
    start: int
    end: int
    variant: str = "base"
    case_exact: bool = False
    score: float = 1.0
    boundary_ok: bool = True

    def as_dict(self, raw: Optional[str] = None, context: int = 0) -> dict:
        d = {
            "sid": self.sid, "tier": self.tier, "needle_kind": self.needle_kind, "needle": self.needle,
            "start": self.start, "end": self.end, "variant": self.variant,
            "case_exact": self.case_exact, "score": round(self.score, 4), "boundary_ok": self.boundary_ok,
        }
        if raw is not None:
            d["text"] = raw[self.start:self.end]
            if context:
                d["before"] = raw[max(0, self.start - context):self.start]
                d["after"] = raw[self.end:self.end + context]
        return d


def hit_label(h: Hit) -> str:
    """Short tier label for rendering: EXACT, NORMALIZED:fi>f, FUZZY@0.91, with ~ for a
    non-boundary match."""
    tag = h.tier if h.variant == "base" else f"{h.tier}:{h.variant}"
    if h.tier == "FUZZY":
        tag += f"@{h.score:.2f}"
    return tag if h.boundary_ok else tag + "~"


def find_all(hay: str, needle: str) -> Iterable[int]:
    """Every (overlapping) start index of needle in hay; nothing for an empty needle."""
    if not needle:
        return
    j = hay.find(needle)
    while j >= 0:
        yield j
        j = hay.find(needle, j + 1)


class _ShingleIndex:
    """Positions of every shingle looked up so far in one document, shared across the needles of
    one search() call (FULL and HALF needles vote the same 5-grams)."""

    def __init__(self, hay: str):
        self.hay = hay
        self._pos: Dict[str, List[int]] = {}

    def positions(self, g: str) -> List[int]:
        p = self._pos.get(g)
        if p is None:
            p = list(find_all(self.hay, g))
            self._pos[g] = p
        return p


def _exact_hits(sid: str, doc: Folded, nd: PreparedNeedle) -> List[Hit]:
    if not nd.ci:
        return []
    hits = []
    # When no lowercase changed length, the ci and norm forms are positionally aligned and the case
    # check is a slice compare; otherwise (U+0130-style) refold the raw span.
    aligned = doc.ci_idx is doc.norm_idx
    for j in find_all(doc.ci, nd.ci):
        s, e = doc.raw_span("ci", j, len(nd.ci))
        case_exact = (doc.norm[j:j + len(nd.ci)] == nd.norm) if aligned else (Folded(doc.raw[s:e]).norm == nd.norm)
        hits.append(Hit(sid, Tier.EXACT, nd.kind, nd.text, s, e, case_exact=case_exact,
                        boundary_ok=doc.boundary_ok(s, e, nd.ci)))
    return hits


def _normalized_hits(sid: str, doc: Folded, nd: PreparedNeedle) -> List[Hit]:
    hits = []
    for name, v in nd.variants.items():
        if len(v) < MIN_TESTABLE_SQUEEZED and nd.kind != "FULL":
            continue
        for j in find_all(doc.squeezed, v):
            s, e = doc.raw_span("squeezed", j, len(v))
            hits.append(Hit(sid, Tier.NORMALIZED, nd.kind, nd.text, s, e, variant=name,
                            boundary_ok=doc.boundary_ok(s, e, nd.squeezed)))
    return hits


def _vote_buckets(s_needle: str, index: _ShingleIndex) -> Tuple[Counter, int]:
    """Vote candidate alignments: every FUZZY_STRIDE-th shingle of the needle, every position it
    occurs at, bucketed by the implied needle start. Returns (votes, votes needed)."""
    k = FUZZY_SHINGLE
    sampled = range(0, len(s_needle) - k + 1, FUZZY_STRIDE)
    votes: Counter = Counter()
    for off in sampled:
        for p in index.positions(s_needle[off:off + k]):
            votes[(p - off) // FUZZY_BUCKET] += 1
    return votes, max(FUZZY_MIN_VOTES, int(FUZZY_MIN_VOTE_FRACTION * len(sampled)))


def _trim_edge_blocks(blocks: list) -> list:
    """Drop stray matching blocks shorter than a shingle at either end: a single coincidental
    letter in the slack must not widen the reported span."""
    while len(blocks) > 1 and blocks[0].size < FUZZY_SHINGLE:
        blocks = blocks[1:]
    while len(blocks) > 1 and blocks[-1].size < FUZZY_SHINGLE:
        blocks = blocks[:-1]
    return blocks


def _score_bucket(s_needle: str, hay: str, bucket: int, threshold: float) -> Optional[Tuple[int, int, float]]:
    """difflib-score the hay window around one candidate alignment; (start, end, score) in
    squeezed offsets when it reaches the threshold."""
    n_needle = len(s_needle)
    anchor = bucket * FUZZY_BUCKET
    slack = max(FUZZY_BUCKET, n_needle // 5)
    lo = max(0, anchor - slack)
    window = hay[lo:anchor + n_needle + slack]
    matcher = difflib.SequenceMatcher(None, s_needle, window, autojunk=False)
    blocks = _trim_edge_blocks([b for b in matcher.get_matching_blocks() if b.size])
    if not blocks:
        return None
    w0 = blocks[0].b
    w1 = blocks[-1].b + blocks[-1].size
    matched = sum(b.size for b in blocks)
    score = 2.0 * matched / (n_needle + (w1 - w0))
    if score < threshold:
        return None
    return lo + w0, lo + w1, score


def _merge_overlaps(found: List[Tuple[int, int, float]]) -> List[Tuple[int, int, float]]:
    merged: List[Tuple[int, int, float]] = []
    for s, e, sc in sorted(found):
        if merged and s < merged[-1][1]:
            if sc > merged[-1][2]:
                merged[-1] = (s, e, sc)
            continue
        merged.append((s, e, sc))
    return merged


def _fuzzy_hits(sid: str, doc: Folded, nd: PreparedNeedle, threshold: float,
                index: Optional[_ShingleIndex] = None) -> List[Hit]:
    s_needle = nd.squeezed
    if len(s_needle) < FUZZY_MIN_SQUEEZED or not doc.squeezed:
        return []
    index = index or _ShingleIndex(doc.squeezed)
    votes, need = _vote_buckets(s_needle, index)
    found = []
    for bucket, n in votes.items():
        if n >= need:
            scored = _score_bucket(s_needle, doc.squeezed, bucket, threshold)
            if scored:
                found.append(scored)
    hits = []
    for s, e, sc in _merge_overlaps(found):
        rs, re_ = doc.raw_span("squeezed", s, e - s)
        hits.append(Hit(sid, Tier.FUZZY, nd.kind, nd.text, rs, re_, score=sc,
                        boundary_ok=doc.boundary_ok(rs, re_, s_needle)))
    return hits


def _dedupe(hits: List[Hit]) -> List[Hit]:
    """One hit per overlapping raw span per (sid, needle), at its strongest tier."""
    hits = sorted(hits, key=lambda h: (h.sid, h.needle_kind, h.needle, h.start, TIER_RANK[h.tier], -h.score))
    out: List[Hit] = []
    for h in hits:
        prev = out[-1] if out else None
        if (prev is not None and prev.sid == h.sid and prev.needle == h.needle
                and prev.needle_kind == h.needle_kind and h.start < prev.end):
            if TIER_RANK[h.tier] < TIER_RANK[prev.tier]:
                out[-1] = h
            continue
        out.append(h)
    return out


def match_needle(sid: str, doc: Folded, nd: Needle | PreparedNeedle, fuzzy: bool = True,
                 threshold: float = FUZZY_THRESHOLD, index: Optional[_ShingleIndex] = None) -> List[Hit]:
    """Every hit of one needle in one document at every tier.

    WINDOW needles are never fuzzy-matched (too short to vote reliably), and a FUZZY hit that
    overlaps an EXACT or NORMALIZED hit is dropped. Overlapping spans collapse to the strongest
    tier (_dedupe). Accepts a raw Needle for convenience; search()/locate() pass PreparedNeedles.
    """
    if isinstance(nd, Needle):
        nd = prepare(nd)
    hits = _exact_hits(sid, doc, nd) + _normalized_hits(sid, doc, nd)
    if fuzzy and nd.kind != "WINDOW":
        covered = [(h.start, h.end) for h in hits]
        for fh in _fuzzy_hits(sid, doc, nd, threshold, index):
            if not any(fh.start < e and s < fh.end for s, e in covered):
                hits.append(fh)
    return _dedupe(hits)


@dataclass
class SearchResult:
    """Everything one search() produced: the phrase, its testability class, the needles tried,
    every hit (uncapped), and how many sources were searched."""

    phrase: str
    testability: str
    needles: List[Needle]
    hits: List[Hit]
    sources_searched: int
    window: int = DEFAULT_WINDOW

    def full_hits(self) -> List[Hit]:
        return [h for h in self.hits if h.needle_kind == "FULL"]

    def totals(self) -> dict:
        """Computed counts: {"all"|"FULL"|"WINDOW"|"HALF": {hits, sources, by_tier}, plus
        "full_per_source": {sid: count of FULL hits}}. Every number here is derived, never typed."""
        def tally(hs: List[Hit]) -> dict:
            by_tier = {str(t): 0 for t in TIERS}          # plain-string keys: printed dicts show values, not reprs
            by_tier.update(Counter(str(h.tier) for h in hs))
            return {"hits": len(hs), "sources": len({h.sid for h in hs}), "by_tier": by_tier}

        out = {"all": tally(self.hits)}
        for kind in NEEDLE_KINDS:
            out[kind] = tally([h for h in self.hits if h.needle_kind == kind])
        out["full_per_source"] = dict(sorted(Counter(h.sid for h in self.full_hits()).items()))
        return out


def grade_absence(result: SearchResult, full_corpus_scope: bool) -> Tuple[str, str]:
    """The one absence policy. Returns (code, verdict) where code is HITS, NOT_GRADABLE, SCOPED
    or ABSENT. Only ABSENT may map to the absence-gradable exit; it requires zero hits at every
    tier, a TESTABLE needle, the default window and a full-corpus scope (every evidence source,
    no --sid)."""
    if result.hits:
        return "HITS", "HITS: evidence of presence exists; it cannot be graded absent"
    if result.testability != "TESTABLE":
        return "NOT_GRADABLE", (f"NOT GRADABLE ({result.testability}): zero hits, but the needle is too short "
                                "or leaves a word gap uncovered; add surrounding words")
    if result.window != DEFAULT_WINDOW:
        return "SCOPED", f"NO HIT at window {result.window}: only the default window {DEFAULT_WINDOW} grades absence"
    if not full_corpus_scope:
        return "SCOPED", "NO HIT in a partial scope (one source or a non-evidence role): never a corpus absence"
    return "ABSENT", (f"ABSENT (gradable): zero hits at every tier for the phrase, {len(result.needles) - 1} "
                      f"sub-needles and their variants across {result.sources_searched} sources")


def search(phrase: str, docs: Mapping[str, Folded], window: int = DEFAULT_WINDOW, sub_needles: bool = True,
           fuzzy: bool = True) -> SearchResult:
    """Search every document for the phrase (and, with sub_needles, its windows and halves).
    Every hit is returned; nothing is sampled or capped."""
    needles = derive_needles(phrase, window) if sub_needles else [Needle(NeedleKind.FULL, phrase)]
    prepared = [prepare(nd) for nd in needles]
    hits: List[Hit] = []
    for sid in sorted(docs):
        doc = docs[sid]
        index = _ShingleIndex(doc.squeezed) if fuzzy else None
        for nd in prepared:
            hits.extend(match_needle(sid, doc, nd, fuzzy=fuzzy, index=index))
    return SearchResult(phrase, testability(phrase, window), needles, hits, len(docs), window)


def locate(phrase: str, docs: Mapping[str, Folded], allow_fuzzy: bool = False) -> Tuple[str, List[Hit]]:
    """Every whole-word span of the FULL phrase at the strongest tier that matches anywhere in
    docs. Returns (tier, hits); ("", []) when nothing matches. A tier with only non-boundary
    hits (the phrase continues a longer word) is returned only when no tier has a boundary hit;
    callers must check boundary_ok before treating such a span as located."""
    nd = prepare(Needle(NeedleKind.FULL, phrase))
    by_tier: Dict[str, List[Hit]] = {t: [] for t in TIERS}
    for sid in sorted(docs):
        for h in match_needle(sid, docs[sid], nd, fuzzy=False):
            by_tier[h.tier].append(h)
    if allow_fuzzy and not any(by_tier[t] for t in (Tier.EXACT, Tier.NORMALIZED)):
        # Fuzzy is expensive and only consulted when the cheaper tiers found nothing.
        for sid in sorted(docs):
            doc = docs[sid]
            by_tier["FUZZY"].extend(_fuzzy_hits(sid, doc, nd, FUZZY_THRESHOLD))
    fallback: Tuple[str, List[Hit]] = ("", [])
    for t in TIERS:
        if not by_tier[t]:
            continue
        ordered = sorted(by_tier[t], key=lambda h: (h.sid, h.start))
        whole = [h for h in ordered if h.boundary_ok]
        if whole:
            return t, whole
        if not fallback[0]:
            fallback = (t, ordered)
    return fallback


# --------------------------------------------------------------------------- answer sentences (plan 0002 Phase C)

# A terminal mark, then any closing quotes/brackets and citation markers ([1], [2, 3]), then whitespace
# and the start of a new sentence (a capital or a digit, optionally after an opening quote, paren or
# bracket).
_CLOSE_Q = "\"'" + chr(0x201D) + chr(0x2019)        # straight, right double, right single
_OPEN_Q = "\"'" + chr(0x201C) + chr(0x2018)         # straight, left double, left single
# The separators a citation marker's list and range take: `[2, 3]`, `[4-6]`, `[4–6]` (en dash), `[4—6]` (em dash). One
# class for the sentence splitter and the citation parser (plan 0006 J, A-3: the splitter knew `-` only, so `[4–6].`
# moved to the next sentence and its claim was attributed wrongly).
CITATION_RANGE_SEPS = "-" + chr(0x2013) + chr(0x2014)
_CITATION_SEPS_CLASS = "[," + CITATION_RANGE_SEPS + "]"
_SENTENCE_END = re.compile("([.!?])((?:[" + _CLOSE_Q + r")\]]|\s?\[\d+(?:\s*" + _CITATION_SEPS_CLASS + r"\s*\d+)*\])*)\s+(?=["
                           + _OPEN_Q + r"(\[]?[A-Z0-9])")
_ABBREVIATIONS = frozenset({"e.g", "i.e", "et al", "al", "fig", "figs", "eq", "dr", "mr", "mrs", "ms", "vs", "cf",
                            "no", "vol", "pp", "p", "ch", "sec", "approx", "etc", "inc", "ltd", "jr", "sr", "st"})
_LIST_MARKER = re.compile(r"(?:\d+|[a-zA-Z]|[ivxIVX]+)[.)]")       # "1." / "a." / "iv)" alone: joins what follows


def _ends_in_abbreviation(text: str) -> bool:
    """A period after a known abbreviation or a single capital initial ("J. Smith") ends no sentence."""
    tail = re.search(r"(\b[A-Za-z]+(?:\.[A-Za-z]+)*(?: al)?)$", text)
    if not tail:
        return False
    word = tail.group(1)
    dotted = "." in word and all(len(part) == 1 for part in word.split("."))      # U.S / Ph.D-style initialisms
    return word.lower() in _ABBREVIATIONS or dotted or (len(word) == 1 and word.isupper())


def split_sentences(answer: str) -> List[str]:
    """An answer's sentences, numbered from 1 by position: every non-blank line is at least one
    sentence (bullets and headings stand alone), and a line splits after . ! ? (with any closing
    quotes and citation markers) when a new sentence starts. A list marker ("1.", "a)") joins the text
    that follows it on its line. Deterministic: the actor never counts."""
    out: List[str] = []
    for raw in answer.splitlines():
        line = raw.strip()
        start = 0
        pieces: List[str] = []
        for m in _SENTENCE_END.finditer(line):
            if m.group(1) == "." and _ends_in_abbreviation(line[start:m.start()]):
                continue
            piece = line[start:m.end(2)].strip()
            if piece:
                pieces.append(piece)
            start = m.end()
        rest = line[start:].strip()
        if rest:
            pieces.append(rest)
        for k, piece in enumerate(pieces):
            if k > 0 and _LIST_MARKER.fullmatch(out[-1]):
                out[-1] = out[-1] + " " + piece
            else:
                out.append(piece)
    return out
