#!/usr/bin/env python3
"""evidence_lint.py -- import-time lint over a prepared claim (plan 0003 Phase C, C2 and C3).

The G1 pilot spent a 31k-119k-token witness on every actor error. Four classes recurred every round and are
detectable by text before any witness runs (plan 0003 section 3, RC4):

  scope-words        a quantifier, modal or cardinal in the claim text that the source does not carry near the
                     located span (C314 "unanimously", C378 "seven", C246 "most", C342 "cannot catch");
  content-coverage   a span whose neighbourhood carries too little of the claim's content (a compound sentence backed
                     by one of its parts: C198, C234, C352);
  quote-coverage     extracted quotes that themselves carry too little of the claim's content (plan 0004 B1, G2 d-4:
                     the quote IS the find, so a find that is only an anchor phrase backs only that phrase);
  premise-overlap    an INFERENCE whose text shares no content word with any premise (C387 cited C371 for C372);
  absence-note       a note or a lead disposition that claims an absence ("not in corpus", "no source") without a
                     logged full-corpus `evidence.py search` behind it (9 of round 2's 18 FAILs);
  predecessor-echo   (a warning, never a refusal) a `--successor-of` text that still carries a word the
                     predecessor's FAIL note or the actor's own note quoted (C402 "email").

Every refusal names its check; the actor overrides one by putting the check name in the spec's `lint_accept` list,
and the override is recorded on the claim (in its hash) and shown on its witness card. A seatbelt with a recorded
override, not a wall (plan 0003 Decision Log, "Lint refusals").

Thresholds were tuned on the G1 registry snapshot (403 claims; the population is the 279 locked span-backed claims and
the 85 locked inferences; handoff `_design/plans/0003-evidence-flow-surgery/handoffs/0003-phase-c-handoff.md` records
the grid). `tests/test_lint_g1.py` pins these numbers:
  * content coverage against the span's COVERAGE_PAD-char neighbourhood at COVERAGE_MIN: 6.5% false positives
    (18/279); trips 3 of the 10 named partial-span FAILs (C198, C234, C352) and C246. Word overlap with the bare quote
    separates nothing: PASSed paraphrases sit at a median coverage of 0.36, so the other 7 (judged semantically, C35
    "reports" against "advisories") are out of a text lint's reach at any tolerable false-positive rate.
  * scope words (quantifiers, modals, number words, a number word carried by its digit form) against the same
    neighbourhood: 7.9% (22/279); trips C246, C342, C205.
  * inference scope words (universal quantifiers only: "cannot"/"no"/"none"/"only"/"most" and counts are an
    inference's own work over its premises) against the premises' texts and quotes: 11.8% (10/85); trips C314, C389,
    C392. C378's "seven" is a count the inference itself asserts and is not caught.
  * premise overlap: 5.9% (5/85); trips C387 (and C389).
  Together: 9 of the 16 named first-pass FAILs, 7 of all 25 span FAILs and 5 of all 13 inference FAILs of G1, for zero
  witness tokens; the plan's "all 16 at <= 10% false positives" was not reachable by text (Phase C handoff).

quote-coverage was tuned on the G2 registry snapshot (plan 0004 B1; `tests/test_lint_g2.py` pins it): at
QUOTE_COVERAGE_MIN 0.60 it refuses 24 of the 26 short-span claims the G2 actor retired before any witness (C1-C14,
C16-C23, C25-C28; C27 at 0.667 and C28 at 0.632 pass) and 7 of the 87 active span-backed claims (8.0%), most of them
claims whose quote does lack a clause and that a witness PASSed from context. It is a rule of the G2 regime, not of G1's:
G1's locked claims were short anchor finds judged on their context and sit at a median quote coverage of 0.33, so 82%
of them would be refused; `test_lint_g1.py` pins the other checks without it. A digit-token check was measured and
dropped (12 false positives, mostly names such as apt28 and nl2kql, and no extra short span caught at 0.60).

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

import evidence_flow_state as fs
import evidence_text as et
from evidence_corpus import Corpus
from evidence_io import Usage
from evidence_schema import PREMISE_KINDS, SEGMENT_KINDS, ClaimKind, LeadDisposition

if TYPE_CHECKING:                       # the store imports this module at runtime (T-0002-c-13 pattern)
    from evidence_store import Registry

COVERAGE_PAD = 300          # chars of source text on each side of a located span the claim's words may come from
COVERAGE_MIN = 0.30         # share of the claim's content words that must appear in the quotes or their neighbourhood
COVERAGE_MIN_WORDS = 4      # a text with fewer content words is too short to measure
QUOTE_COVERAGE_MIN = 0.60   # share of the claim's content words its extracted quotes themselves must carry (plan 0004 B1)
SCOPE_WORDS = frozenset("""all every always never none no only unanimously entirely systematically universally cannot
prevents prevent guarantees guarantee proves prove most majority significantly""".split())
NUMBER_VALUES = {w: str(n) for n, w in enumerate("""zero one two three four five six seven eight nine ten eleven twelve
thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty""".split())}
NUMBER_VALUES.update(thirty="30", forty="40", fifty="50", sixty="60", seventy="70", eighty="80", ninety="90", hundred="100",
                     thousand="1000", million="1000000", billion="1000000000")
NUMBER_WORDS = frozenset(NUMBER_VALUES)
SEGMENT_SCOPE_WORDS = SCOPE_WORDS | NUMBER_WORDS     # what a span-backed claim may not add to its source
# What an INFERENCE may not assert beyond its premises: universal quantifiers. "cannot", "no", "none", "only", "most"
# and counts are an inference's own work over its premises (measured: including them doubles the false positives).
INFERENCE_SCOPE_WORDS = frozenset("""all every always never unanimously entirely systematically universally prevents
prevent guarantees guarantee proves prove""".split())
ABSENCE_PHRASES = ("not in corpus", "not in the corpus", "no corpus", "no source", "none of the sources", "absent",
                   "not discussed", "no evidence")
CHECKS = ("scope-words", "content-coverage", "quote-coverage", "premise-overlap", "absence-note")
STOPWORDS = frozenset("""a an the and or but if then else of to in on at by for from with without as is are was were be
been being am do does did done have has had having this that these those it its they them their there here which who
whom whose what when where why how not nor so such than too very can could may might must shall should will would into
onto over under up down out off again further once about above below between through during before after also both
each few more other some any own same just only s t don now we our ours you your yours he him his she her hers i me
my mine one ones per via vs versus etc eg ie et al while whether within across among toward towards upon rather yet
still even already""".split())
_SUFFIXES = ("ations", "ation", "ingly", "ings", "ing", "edly", "ments", "ment", "ness", "ities", "ity", "ers", "ed",
             "es", "s", "ly", "al", "er", "est", "ive", "ized", "ised", "ize", "ise")
_TOKEN = re.compile(r"[a-z0-9]+(?:[.'][a-z0-9]+)*")
_TOKEN_COMPOUND = re.compile(r"[a-z0-9]+(?:[-.'][a-z0-9]+)*")
# Quote characters are built with chr() so this source stays pure ASCII (the Write tool decodes escape text).
_OPEN_QUOTES = "\"'" + chr(0x2018) + chr(0x201C)
_CLOSE_QUOTES = "\"'" + chr(0x2019) + chr(0x201D)
_QUOTED = re.compile(f"[{_OPEN_QUOTES}]([^{_CLOSE_QUOTES}]{{2,60}})[{_CLOSE_QUOTES}]")


class LintHit(NamedTuple):
    """One lint hit: `check` is a name from CHECKS, `detail` the reason shown in the refusal and on the witness card."""
    check: str
    detail: str


# --------------------------------------------------------------------------- words


def stem(word: str) -> str:
    """Light suffix stripping (deterministic, no dictionary): enough to match 'generated' with 'generation'."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[:-len(suffix)]
    return word


def tokens(text: Optional[str], compounds: bool = False) -> List[str]:
    """Lowercased folded tokens; with `compounds`, a hyphenated word (zero-shot, two-stage) stays one token."""
    return (_TOKEN_COMPOUND if compounds else _TOKEN).findall(et.Folded(text or "").ci)


def content_words(text: Optional[str]) -> Set[str]:
    """The stemmed content words of a text: stopwords and short tokens dropped, digits kept."""
    return {stem(t) for t in tokens(text) if t not in STOPWORDS and (len(t) >= 3 or t.isdigit())}


def neighbourhood(corpus: Corpus, segments: Iterable[dict], pad: int = COVERAGE_PAD) -> str:
    """The source text around every located span: what a paraphrase of the span may draw its words from."""
    return " ".join(corpus.raw(s["sid"])[max(0, s["start"] - pad):s["end"] + pad] for s in segments)


def _quotes(c: dict) -> str:
    return " ".join(s["quote"] for s in c.get("segments") or [])


def _premise_text(reg: "Registry", c: dict) -> str:
    return " ".join(f"{p['text']} {_quotes(p)}" for pid in c.get("premises") or [] if (p := reg.claims.get(pid)))


# --------------------------------------------------------------------------- the checks


def coverage(text: str, hay: str) -> Tuple[Optional[float], List[str]]:
    """(share of the text's content words found in `hay`, the missing words); (None, []) for a text too short."""
    words = content_words(text)
    if len(words) < COVERAGE_MIN_WORDS:
        return None, []
    missing = sorted(words - content_words(hay))
    return round(1 - len(missing) / len(words), 3), missing


def scope_misses(text: str, hay: str, words: frozenset) -> List[str]:
    """The scope words of `text` (a hyphenated compound is a name, never a count) that `hay` does not carry. A number
    word is carried by its digit form too ("temperature zero" against "temperature 0"). A count the text writes as a
    digit is not checked: `words` holds no digits (measured 2026-10-29: digits cost 15% false positives on the span
    population; a NUMERIC claim's value is checked at import by its own rule)."""
    hay_tokens = set(tokens(hay))
    hay_stems = {stem(t) for t in hay_tokens}

    def carried(t: str) -> bool:
        return t in hay_tokens or stem(t) in hay_stems or NUMBER_VALUES.get(t) in hay_tokens
    return sorted({t for t in tokens(text, compounds=True) if "-" not in t and t in words and not carried(t)})


def quote_coverage(prepared: dict) -> Optional[LintHit]:
    """The quote-coverage hit of a span-backed claim, or None: its text measured against its own extracted quotes, no
    corpus (plan 0004 B1, G2 d-4: C1's quote carried the 89.4% clause of a four-figure claim and the window check, which
    counts the span's context, passed all 28 short spans)."""
    share, missing = coverage(prepared.get("text") or "", _quotes(prepared))
    if share is None or share >= QUOTE_COVERAGE_MIN:
        return None
    return LintHit("quote-coverage", f"{share:.2f} of the text's content words are in the extracted quote(s) (minimum "
                                     f"{QUOTE_COVERAGE_MIN:.2f}); missing {missing[:8]}: the quote IS the find, so the "
                                     "find must carry every part of the proposition (use a multi-segment find with gaps "
                                     "for a claim spanning two clauses)")


def check_claim(reg: "Registry", corpus: Corpus, prepared: dict) -> List[LintHit]:
    """Every lint hit on a prepared claim (pure; the caller decides which hits the spec accepted)."""
    kind = ClaimKind(prepared["kind"])
    text = prepared.get("text") or ""
    hits: List[LintHit] = []
    segments = prepared.get("segments") or []
    if kind in SEGMENT_KINDS and kind != ClaimKind.QUOTE and segments:
        hay = neighbourhood(corpus, segments)
        missed = scope_misses(text, hay, SEGMENT_SCOPE_WORDS)
        if missed:
            hits.append(LintHit("scope-words", f"{missed} in the text but not within {COVERAGE_PAD} chars of the located "
                                               "span(s); a quantifier or count the source does not carry is an overstatement"))
        share, missing = coverage(text, hay)
        if share is not None and share < COVERAGE_MIN:
            hits.append(LintHit("content-coverage", f"{share:.2f} of the text's content words are within {COVERAGE_PAD} chars "
                                                    f"of the span(s) (minimum {COVERAGE_MIN:.2f}); missing {missing[:8]}: the "
                                                    "span may carry only part of a compound claim"))
        hit = quote_coverage(prepared)
        if hit:
            hits.append(hit)
    if kind in PREMISE_KINDS and prepared.get("premises"):
        hay = _premise_text(reg, prepared)
        missed = scope_misses(text, hay, INFERENCE_SCOPE_WORDS)
        if missed:
            hits.append(LintHit("scope-words", f"{missed} in the inference but in none of its premises {prepared['premises']}: "
                                               "a universal the premises do not carry"))
        if not (content_words(text) & content_words(hay)):
            hits.append(LintHit("premise-overlap", f"no content word of the text appears in any premise "
                                                   f"{prepared['premises']}; check the premise ids"))
    return hits


def absence_phrase(text: Optional[str]) -> Optional[str]:
    """The first absence phrase a note or reason carries, or None."""
    low = et.Folded(text or "").ci
    return next((p for p in ABSENCE_PHRASES if p in low), None)


def absence_note_problem(text: Optional[str], searched: List[dict], backed: bool) -> Optional[str]:
    """Why a note or disposition reason that claims an absence is refused: no `--searched S<n>` names a full-corpus
    search and no absence record backs the item (an ABSENCE claim's own `claim absent` record, or the BOUNDARY lead's
    absence claim). A one-source search proves nothing about the corpus."""
    phrase = absence_phrase(text)
    if phrase is None or backed or any(s.get("full_scope") for s in searched):
        return None
    partial = [s["id"] for s in searched]
    return (f"the text claims an absence ({phrase!r}) but " + (f"{partial} searched one source or a partial role set"
            if partial else "names no search") + "; run `evidence.py search \"<phrase>\"` over the whole corpus and pass "
            "--searched S<n>, or back the item with an ABSENCE claim's record")


def _quoted_words(text: Optional[str]) -> Set[str]:
    """The tokens inside quotation marks in a note (tokens are already lowercase: `Folded.ci`)."""
    return {w for q in _QUOTED.findall(text or "") for w in tokens(q)}


def predecessor_echo(reg: "Registry", predecessor: Optional[str], text: str) -> Optional[str]:
    """A warning when a successor's text still carries a word the predecessor's FAIL note or the actor's own notes on it
    quoted (G1 C402 carried C387's unsupported 'email' qualifier despite the actor's note)."""
    if not predecessor:
        return None
    _, item = reg.find_item(predecessor)
    if item is None:
        return None
    fails = [(vid, o) for vid, o in fs.item_outcomes(reg.flow, predecessor) if o.get("outcome") == fs.Outcome.FAILED]
    quoted = {w for _, o in fails for w in _quoted_words(o.get("note"))}
    quoted |= {w for n in item.get("notes") or [] for w in _quoted_words(n.get("text"))}
    echoed = sorted((set(tokens(text)) & quoted) - STOPWORDS)
    if not echoed:
        return None
    sources = "; ".join(f"{vid} {o.get('reason')}: {o.get('note') or ''}" for vid, o in fails)[:300]
    return (f"successor of {predecessor} still carries {echoed}, which a FAIL note or your own note on {predecessor} "
            f"quoted ({sources or 'actor notes'})")


def disposition_overlap(reg: "Registry", ld: dict, disposition: dict) -> Optional[str]:
    """A note (plan 0005 B5, never a refusal) when a CHASED disposition's lead text shares no content word with what it
    says chased it: the named ask's answer, or the named claims' texts and quotes (G3 L9 was disposed CHASED by an ask
    whose answer never touched it; the actor wrote the disposition from a truncated terminal print)."""
    if disposition.get("kind") != LeadDisposition.CHASED:
        return None
    words = content_words(ld.get("text"))
    if not words:
        return None
    if disposition.get("ask"):
        a = reg.asks.get(str(disposition["ask"])) or {}
        hay, named = a.get("answer") or "", f"ask {disposition['ask']}'s answer"
    else:
        cids = [str(c) for c in disposition.get("claims") or []]
        hay = " ".join(f"{c.get('text') or ''} {_quotes(c)}" for cid in cids if (c := reg.claims.get(cid)))
        named = f"claims {cids}"
    if words & content_words(hay):
        return None
    return (f"disposition-overlap: the lead's text shares no content word with {named}; check that this is what "
            "chased it (a witness judges DISPOSITION-UNSUPPORTED)")


def accepted(spec: dict) -> Set[str]:
    """The checks a spec overrides (`lint_accept: ["content-coverage"]`); an unknown name is Usage."""
    raw = spec.get("lint_accept")
    if raw is None:
        return set()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise Usage("lint_accept must be a list of check names")
    bad = sorted(set(raw) - set(CHECKS))
    if bad:
        raise Usage(f"lint_accept names {bad}; the checks are {list(CHECKS)}")
    return set(raw)


def refusal_text(hits: List[LintHit]) -> str:
    """One refusal naming every check that hit and how to override it."""
    names = sorted({h.check for h in hits})
    return ("lint: " + "; ".join(f"{h.check}: {h.detail}" for h in hits)
            + f". To import it anyway add lint_accept: {names} to the spec; the override is recorded on the claim "
              "and shown to the witness")


def accept_record(hits: List[LintHit], accepted_checks: Set[str]) -> Dict[str, str]:
    """What the claim records of the hits the actor accepted: {check: detail}, the check names entering its hash."""
    return {h.check: h.detail for h in hits if h.check in accepted_checks}
