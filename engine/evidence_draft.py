#!/usr/bin/env python3
"""evidence_draft.py -- `claim draft A<n>` and the grounding-health line (plan 0003 Phase C, C1).

The G1 actor hand-authored about 80 items per answer and wrote five helpers mid-run to do it (handoff 0009 RC4). This
module replaces the drafting half of that work from NotebookLM's own citation list, which `evidence.py ask` now stores
on the ask record (`references`: citation number, source id, cited passage):

  * `draft(reg, corpus, aid)`: a staging file for `claim import`: one spec per cited sentence and cited source, with
    `sid` from the reference and `find` = the window of the source's text over the cited passage that carries most of
    the sentence's content words and locates uniquely, two windows with an `other` gap when one falls short of the
    quote-coverage bar (plan 0004 B2, G2 d-3: the earlier first-locating phrase was the passage's opening, and 0 of
    152 G2 specs imported as drafted); `coverage` = the share of the text's content words the find carries; kind
    ASSERTION (ATTRIBUTION when the sentence names an author and the name locates); the sentence without citation
    markers or NotebookLM's markdown labels, as the proposition for the actor to correct. A reference that names a source
    outside the corpus or whose passage locates nowhere is an UNLOCATED entry. The draft never grades and never
    imports: the actor prunes, corrects, imports, then grades (plan 0003 Decision Log, "`claim draft` never grades").
  * `grounding_health(corpus, references, answer)`: printed at ask time (g-28: A2's references pointed at unrelated
    passages and its text carried fabricated arXiv ids; only the actor's manual location caught it): how many
    references locate, which name a source not in the corpus, and which arXiv ids in the answer no source text carries.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

import evidence_lint as lint
import evidence_text as et
from evidence_corpus import ROLES, Ambiguous, Corpus, NoSpan, Partial, select_span
from evidence_io import Usage, decode, now, read_json
from evidence_store import Registry

CITATION_RE = re.compile(r"\[(\d+(?:\s*[," + et.CITATION_RANGE_SEPS + r"]\s*\d+)*)\]")   # [1], [2, 3], [4-6], [4–6]
_CITATION_SEP = re.compile(r"\s*,\s*")
_RANGE_SEP = re.compile(r"\s*[" + et.CITATION_RANGE_SEPS + r"]\s*")                   # the class evidence_text splits on (A-3)
# 2603.14150, 2401.00001v2; a sentence-ending period is not a continuation (plan 0004 B3: `(?![\d.])` missed "See
# 2603.14150." at the end of a sentence)
ARXIV_RE = re.compile(r"(?<![\d.])(\d{4}\.\d{4,5})(?:v\d+)?(?!\d|\.\d)")
AUTHOR_RE = re.compile(r"\b(?:by|from|according to)\s+((?:[A-Z][\w-]+)(?:\s+(?:and|&)\s+[A-Z][\w-]+)?)(?:\s+et al\.?)?")
MAX_CITATION_RANGE = 20          # [4-6] is a range; [4-60] is not a citation
PHRASE_SIZES = (8, 12, 16)      # words in a candidate find phrase, widened when the shorter one is ambiguous
PHRASE_STARTS = range(0, 24, 4)  # the passage is scanned from its start; a later window when the first does not locate
MIN_PHRASE_WORDS = 4
MIN_PHRASE_CHARS = 20
FIND_MAX_WORDS = 40              # a drafted find longer than this is a passage, not the span of one proposition
FIND_CANDIDATES = 12             # best-covering windows tried against the corpus per find (each is one select_span)
REGION_SLACK = 40                # chars of source text beyond each end of the cited passage a drafted find may use
SOURCE_CHUNK = 120               # words in the whole-source stretch searched when the cited region falls short
SOURCE_STEP = 40
REFERENCE_PREVIEW = 160
WEAK_GROUNDING_SHARE = 0.5       # half or fewer references locating: the citations are not usable as they stand


# --------------------------------------------------------------------------- references


def compact_references(raw: object) -> List[dict]:
    """NotebookLM's `references` list reduced to what the draft and the health line use: citation number, source id,
    cited passage. Malformed entries are dropped (the raw file keeps everything)."""
    out = []
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("source_id"), str):
            continue
        n = r.get("citation_number")
        if not isinstance(n, int) or isinstance(n, bool):
            continue
        out.append({"citation_number": n, "source_id": r["source_id"], "cited_text": str(r.get("cited_text") or "")})
    return out


def references_of(a: dict) -> List[dict]:
    """An ask's references: the record's own list (asks since plan 0003 C1), else the raw answer file the ask names
    (every `evidence.py ask` wrote one; a G1 ask holds only the count). An unreadable file is a refusal that names it,
    never an empty list that reads as "no citations"."""
    if isinstance(a.get("references"), list):
        return compact_references(a["references"])
    path = (a.get("source") or {}).get("file")
    if not path:
        return []
    parsed = read_json(path, "raw answer")
    return compact_references((parsed or {}).get("references") if isinstance(parsed, dict) else None)


def by_citation(refs: List[dict]) -> Dict[int, List[dict]]:
    """References grouped by citation number (one number may cite several passages)."""
    out: Dict[int, List[dict]] = {}
    for r in refs:
        out.setdefault(r["citation_number"], []).append(r)
    return out


def citation_numbers(sentence: str) -> List[int]:
    """The citation numbers a sentence carries: [1], [2, 3] and [4-6] all count, in order, once each. A bracket that
    is not a citation ([1-2-3], a date like [2024-10-30]) contributes nothing."""
    out: List[int] = []
    for group in CITATION_RE.findall(sentence):
        for part in _CITATION_SEP.split(group):
            bounds = _RANGE_SEP.split(part)
            if len(bounds) == 2:
                lo, hi = int(bounds[0]), int(bounds[1])
                if 0 < hi - lo <= MAX_CITATION_RANGE:
                    out.extend(range(lo, hi + 1))
            elif len(bounds) == 1 and part.strip().isdigit():
                out.append(int(part))
    return list(dict.fromkeys(out))


def strip_citations(sentence: str) -> str:
    """The sentence without its citation markers, the space a removed marker left before punctuation closed."""
    text = re.sub(r"\s+", " ", CITATION_RE.sub("", sentence)).strip()
    return re.sub(r"\s+([.,;:!?])", r"\1", text)


# "* **Evaluation Metric**:", "1. **Accuracy**:", "**Metric:**", "* *Findings*:" (a label needs its colon, inside or after)
_MD_LABEL = re.compile(r"^\s*(?:(?:\d+\.|[*\-])\s+)?(?:\*\*[^*]{1,80}:\*\*|\*\*[^*]{1,80}\*\*\s*:|\*[^*\s][^*]{0,80}\*\s*:)\s*")
_MD_ASIDE = re.compile(r"\*\([^)]{0,120}\)\*")                                                  # "*(Single-source finding)*"
_MD_ARROW = re.compile(r"\\{1,2}\(\s*\\{1,2}rightarrow\s*\\{1,2}\)")                           # "\\(\rightarrow\\)"
_MD_MARKS = re.compile(r"\*{1,2}|^#{1,6}\s+|^\s*[*\-]\s+")


def clean_sentence(sentence: str) -> str:
    """A drafted claim's text (plan 0004 B2): the sentence without its citation markers and without NotebookLM's
    markdown, i.e. a leading bullet and bold or italic label ("* **Evaluation Metric**:"), italic asides ("*(Single-source
    finding)*"), LaTeX arrows and emphasis marks. The label's words are the answer's layout, not the proposition, and
    no source carries them, so they would count against the quote's coverage."""
    text = _MD_ARROW.sub("->", _MD_ASIDE.sub("", _MD_LABEL.sub("", sentence)))
    return strip_citations(_MD_MARKS.sub("", text))


# --------------------------------------------------------------------------- locating


def distinctive_phrase(corpus: Corpus, sid: str, passage: str) -> Optional[str]:
    """The first window of the cited passage that `select_span` locates uniquely in the source: PHRASE_SIZES words from
    each PHRASE_STARTS offset, widened while the window is ambiguous or only inside a longer word, slid forward when it
    locates nowhere. None when no window locates (the passage is not the source's text)."""
    words = passage.split()
    for start in PHRASE_STARTS:
        if start >= len(words):
            break
        for size in PHRASE_SIZES:
            chunk = words[start:start + size]
            phrase = " ".join(chunk)
            if len(chunk) < MIN_PHRASE_WORDS or len(phrase) < MIN_PHRASE_CHARS:
                break
            try:
                select_span(corpus, sid, phrase)
                return phrase
            except (Ambiguous, Partial):
                continue                   # a wider window may be unique or end on a word boundary
            except (NoSpan, Usage):
                break                      # nothing from this offset locates; slide forward
    return None


@lru_cache(maxsize=65536)
def _word_stems(word: str) -> FrozenSet[str]:
    """One word's content stems, memoised (pyreview Phase B: building a Folded per word was 69% of a draft's time;
    89% of the words of a source repeat). Frozen, so the shared value cannot be mutated."""
    return frozenset(lint.content_words(word))


def _stems_of(words: List[str]) -> List[FrozenSet[str]]:
    return [_word_stems(w) for w in words]


def _overlaps(lo: int, hi: int, avoid: Tuple[int, int]) -> bool:
    return lo < avoid[1] and hi > avoid[0]


def _windows(stems: List[FrozenSet[str]], target: Set[str]) -> List[Tuple[int, int, int]]:
    """Every word window of the region whose first and last word carry a target stem (any other window is dominated by
    a shorter one), as (-covered, length, i), the window being words[i:i + length]: best coverage, then the shortest,
    then the earliest. FIND_MAX_WORDS bounds a window."""
    out: List[Tuple[int, int, int]] = []
    for i, first in enumerate(stems):
        if not first & target:
            continue
        covered: Set[str] = set()
        for j in range(i, min(len(stems), i + FIND_MAX_WORDS)):
            gained = stems[j] & target
            if not gained:
                continue
            covered |= gained
            if j + 1 - i >= MIN_PHRASE_WORDS:
                out.append((-len(covered), j + 1 - i, i))
    out.sort()
    return out


def _locate_window(corpus: Corpus, sid: str, words: List[str], i: int, size: int) -> Optional[Tuple[int, int]]:
    """(i, j) for the window words[i:i+size], widened by a word at a time on the right while ambiguous or only inside a
    longer word; None when it does not locate (the passage's text is not the source's at that point)."""
    for j in range(i + size, min(len(words), i + FIND_MAX_WORDS) + 1):
        phrase = " ".join(words[i:j])
        if len(phrase) < MIN_PHRASE_CHARS:
            continue
        try:
            select_span(corpus, sid, phrase)
            return i, j
        except (Ambiguous, Partial):
            continue
        except (NoSpan, Usage):
            return None
    return None


def _best_located(corpus: Corpus, sid: str, words: List[str], stems: List[FrozenSet[str]], target: Set[str],
                  avoid: Tuple[int, int] = (0, 0)) -> Optional[Tuple[int, int, Set[str]]]:
    """The best-covering window that locates uniquely and does not overlap `avoid`: (i, j, the target stems it
    carries). At most FIND_CANDIDATES windows are tried against the corpus."""
    tried = 0
    for _neg, size, i in _windows(stems, target):
        if _overlaps(i, i + size, avoid):
            continue
        tried += 1
        if tried > FIND_CANDIDATES:
            break
        got = _locate_window(corpus, sid, words, i, size)
        if got and not _overlaps(got[0], got[1], avoid):
            return got[0], got[1], set().union(*stems[got[0]:got[1]]) & target
    return None


def cited_region(corpus: Corpus, sid: str, passage: str, anchor: str) -> Tuple[List[str], List[FrozenSet[str]]]:
    """The source's own words over the cited passage: located through `anchor` (the passage phrase that locates
    uniquely), REGION_SLACK chars wider on each side, cut words at the edges dropped. NotebookLM's cited text differs
    from the source at line breaks, hyphenation and figure residue, so a window of the passage itself often locates
    nowhere; a window of the source's text always locates (ambiguity aside). The anchor's offset is measured in the
    whitespace-collapsed passage, the form `distinctive_phrase` joined it from."""
    hit, _ = select_span(corpus, sid, anchor)
    raw = corpus.raw(sid)
    flat = " ".join(passage.split())
    lo = max(0, hit.start - max(0, flat.find(anchor)) - REGION_SLACK)
    hi = min(len(raw), lo + len(flat) + 2 * REGION_SLACK)
    words = raw[lo:hi].split()
    start = 1 if lo > 0 else 0                          # a word cut by the slice edge is dropped
    end = len(words) - 1 if hi < len(raw) else len(words)
    return words[start:end], _stems_of(words[start:end])


StemCache = Dict[str, Tuple[List[str], List[FrozenSet[str]]]]   # sid -> (the source's words, their content stems)


def _chunk_starts(n: int) -> List[int]:
    """SOURCE_STEP strides over n words, plus the last full chunk, so the source's tail is reachable (pyreview Phase B:
    the stride alone never covered up to SOURCE_STEP - 1 final words)."""
    starts = list(range(0, max(1, n - SOURCE_CHUNK + 1), SOURCE_STEP))
    if n > SOURCE_CHUNK and starts[-1] != n - SOURCE_CHUNK:
        starts.append(n - SOURCE_CHUNK)
    return starts


def source_region(corpus: Corpus, sid: str, target: Set[str], cache: StemCache
                  ) -> Tuple[List[str], List[FrozenSet[str]]]:
    """The SOURCE_CHUNK-word stretch of the whole source (stepped by SOURCE_STEP) carrying most of the target stems: where
    a drafted find is looked for when the cited region falls short (plan 0004 B2). NotebookLM's citation is a hint,
    not the evidence: the witness judges the span against the corpus wherever it sits."""
    if sid not in cache:
        words = corpus.raw(sid).split()
        cache[sid] = (words, _stems_of(words))
    words, stems = cache[sid]
    best, at = -1, 0
    for i in _chunk_starts(len(words)):
        got = len(set().union(*stems[i:i + SOURCE_CHUNK]) & target)
        if got > best:
            best, at = got, i
    return words[at:at + SOURCE_CHUNK], stems[at:at + SOURCE_CHUNK]


def _find_in(corpus: Corpus, sid: str, region: Tuple[List[str], List[FrozenSet[str]]], target: Set[str]
             ) -> Optional[Tuple[List[str], Set[str]]]:
    """The best-covering locating window of a region (its words and their stems), plus a second disjoint one when the
    first falls short of the quote-coverage bar and the second carries something more: (finds in source order, the
    target stems they carry)."""
    words, stems = region
    first = _best_located(corpus, sid, words, stems, target)
    if first is None:
        return None
    i, j, covered = first
    spans = [(i, j)]
    if len(covered) / len(target) < lint.QUOTE_COVERAGE_MIN:
        second = _best_located(corpus, sid, words, stems, target - covered, avoid=(i, j))
        if second is not None and second[2]:
            spans = sorted([(i, j), second[:2]])
            covered = covered | second[2]
    return [" ".join(words[a:b]) for a, b in spans], covered


def sentence_find(corpus: Corpus, sid: str, passage: str, text: str, anchor: str,
                  cache: Optional[StemCache] = None) -> Optional[Tuple[List[str], float, str]]:
    """The find for a drafted claim (plan 0004 B2, G2 d-3): the window that carries most of the sentence's content
    words and numbers and locates uniquely in the source, two disjoint windows (an `other` gap) when one falls short of
    the quote-coverage bar. Looked for first in the cited region (`cited_region`); when that falls short of the bar,
    in the best stretch of the whole source (`source_region`), the better of the two kept. Returns (finds, share of
    the text's content words they carry, "cited" or "source"), or None when no window carrying a content word locates.
    Measured on G2 (A1, A4; title-only sentences excluded): cited region only, 9/67 and 2/48 import as drafted; with the
    whole-source fallback, 32/67 and 6/48."""
    target = lint.content_words(text)
    if not target:
        return None
    best: Optional[Tuple[List[str], float, str]] = None
    regions = (("cited", lambda: cited_region(corpus, sid, passage, anchor)),
               ("source", lambda: source_region(corpus, sid, target, cache if cache is not None else {})))
    for name, region in regions:
        found = _find_in(corpus, sid, region(), target)
        if found is not None:
            share = round(len(found[1]) / len(target), 3)
            if best is None or share > best[1]:
                best = (found[0], share, name)
        if best is not None and best[1] >= lint.QUOTE_COVERAGE_MIN:
            break
    return best


def _author(corpus: Corpus, sid: str, sentence: str) -> Optional[str]:
    """The author name a sentence attributes to, when the name locates whole in the source (an ATTRIBUTION claim needs
    `attributed_to` to locate; otherwise the spec stays an ASSERTION)."""
    m = AUTHOR_RE.search(sentence)
    if not m:
        return None
    name = m.group(1).split()[-1]
    _, hits = et.locate(name, corpus.select(ROLES, sid))
    return name if any(h.boundary_ok for h in hits) else None


# --------------------------------------------------------------------------- grounding health


def grounding_health(corpus: Corpus, references: List[dict], answer: str) -> dict:
    """What the ask's citation list is worth: how many references locate (their passage has a phrase that locates in the
    source they name), which name a source outside the corpus, and which arXiv ids the answer text carries that no
    source text does (the A2 class, g-28)."""
    located = 0
    unlocated: List[int] = []
    missing_sources: List[str] = []
    for r in references:
        sid = r["source_id"]
        if sid not in corpus.by_sid:
            missing_sources.append(sid)
            unlocated.append(r["citation_number"])
            continue
        if distinctive_phrase(corpus, sid, r["cited_text"]):
            located += 1
        else:
            unlocated.append(r["citation_number"])
    return {"references": len(references), "located": located, "unlocated": sorted(set(unlocated)),
            "sources_not_in_corpus": sorted(set(missing_sources)), "arxiv_ids_not_in_corpus": _foreign_arxiv_ids(corpus, answer)}


def _foreign_arxiv_ids(corpus: Corpus, answer: str) -> List[str]:
    """The arXiv ids the answer carries that no source's text or title carries as a whole id. A source's title is often
    its URL (https://arxiv.org/pdf/2207.10397) while its text never repeats the id (plan 0004 B3, G2 d-5: A4's two false
    alarms); a whole-id match, not a substring, so a truncated "2401.0000" is not carried by "2401.00001"."""
    ids = sorted(set(ARXIV_RE.findall(answer or "")))
    if not ids:
        return []
    held = set(ARXIV_RE.findall(" ".join(str(s.get("title") or "") for s in corpus.by_sid.values())))
    for sid in corpus.by_sid:
        held.update(ARXIV_RE.findall(corpus.raw(sid)))
    return [x for x in ids if x not in held]


def health_line(h: Optional[dict]) -> str:
    """The one-line grounding health printed after an ask (and by `ask show`)."""
    if not h:
        return "grounding: no reference list stored for this ask (an ask from before plan 0003 C); the ASK worker locates its claims"
    if not h["references"]:
        return ("grounding: the answer carries no references (author-year brackets or none); GROUNDING WEAK: the ASK worker "
                "evaluates it and locates its claims from the text; if its eval finds the grounding insufficient, re-ask "
                "with the question itself asking for numbered citations (`--cite` appends the instruction; when it was "
                "already on, the wording of the question has to carry it)")
    missing = h.get("sources_not_in_corpus") or []
    unlocated = h.get("unlocated") or []
    foreign = h.get("arxiv_ids_not_in_corpus") or []
    line = f"grounding: {h['located']} of {h['references']} references locate in the source they name"
    if missing:
        line += (f"; {len(missing)} reference(s) name a source not in the corpus: "
                 + ", ".join(s[:8] for s in missing))
    if unlocated and not missing:
        line += f"; citations not locating: {unlocated[:12]}"
    if foreign:
        line += f"; arXiv ids in the answer that no source text carries: {foreign} (check them before citing anything near them)"
    if h["located"] <= WEAK_GROUNDING_SHARE * h["references"]:
        line += ". GROUNDING WEAK: the ASK worker judges it; expect misreadings, and re-ask if its eval says insufficient"
    return line


# --------------------------------------------------------------------------- the draft


def _spec(corpus: Corpus, k: int, sentence: str, phrase: str, ref: dict, cache: StemCache) -> dict:
    """One drafted spec: the find from `sentence_find` (the opening phrase only when no window carrying a content word
    of the sentence locates), its share of the text's content words as `coverage`, where it was found as `region`
    (`cited` passage or the whole `source`), and the gap a two-part find needs."""
    sid = ref["source_id"]
    text = clean_sentence(sentence)
    found = sentence_find(corpus, sid, ref["cited_text"], text, phrase, cache)
    finds, share, region = found if found else ([phrase], lint.coverage(text, phrase)[0], "cited")
    spec = {"kind": "ASSERTION", "sid": sid[:8], "find": finds if len(finds) > 1 else finds[0], "sentences": [k],
            "text": text, "citations": [ref["citation_number"]], "coverage": share, "region": region,
            "reference": ref["cited_text"][:REFERENCE_PREVIEW]}
    if len(finds) > 1:
        spec["gaps"] = [{"class": "other"}]
    author = _author(corpus, sid, sentence)
    if author:
        spec.update(kind="ATTRIBUTION", attributed_to=author)
    return spec


def _unlocated(k: int, ref: dict, reason: str) -> dict:
    """One UNLOCATED entry (one shape for both reasons): the sid prefix the specs use and the full id."""
    return {"sentence": k, "citation": ref["citation_number"], "sid": ref["source_id"][:8], "source_id": ref["source_id"],
            "reason": reason, "reference": ref["cited_text"][:REFERENCE_PREVIEW]}


# Plan 0005 B4 (G3 row 7: 0 of 145 specs imported as drafted, because every answer sentence was a whole markdown table
# row and no source carries a row): a row-shaped sentence is split into its cells, and each cell that carries enough
# content words becomes its own spec with its own find search.
ROW_MIN_SEPARATORS = 2       # `a | b | c`: two or more pipes with content on each side
CELL_MIN_WORDS = 3           # a cell with fewer content words (a dialect name, a column label) drafts no spec


def row_cells(sentence: str) -> Optional[List[str]]:
    """The cells of a row-shaped sentence (plan 0005 B4) that carry at least CELL_MIN_WORDS content words, the row's
    citation markers appended to every cell so its references apply to each. None for a sentence that is not a row
    (fewer than ROW_MIN_SEPARATORS pipes with content words between them); [] for a row none of whose cells qualifies,
    which drafts nothing (pyreview B Correctness: a short-celled data row must not fall back to a whole-row spec)."""
    parts = [p.strip(" \t*") for p in strip_citations(sentence).strip().strip("|").split("|")]
    words = [lint.content_words(p) for p in parts]
    if len(parts) < ROW_MIN_SEPARATORS + 1 or sum(1 for w in words if w) < ROW_MIN_SEPARATORS:
        return None
    markers = " ".join(f"[{g}]" for g in CITATION_RE.findall(sentence))
    return [f"{p} {markers}".strip() for p, w in zip(parts, words) if len(w) >= CELL_MIN_WORDS]


def draft(reg: Registry, corpus: Corpus, aid: str) -> dict:
    """The staging document for one ask: `claims` (one spec per cited sentence and cited source, the first reference of
    each pair that locates giving the find phrase; a row-shaped sentence drafts one spec per cell instead, plan 0005
    B4), `unlocated` (references whose source is not in the corpus or whose passage locates nowhere), and the grounding
    health. Nothing is graded or imported."""
    a = reg.get_ask(aid)
    refs = references_of(a)
    by_n = by_citation(refs)
    specs: List[dict] = []
    unlocated: List[dict] = []
    seen: Dict[Tuple[int, int, str], dict] = {}
    cache: StemCache = {}
    phrases: Dict[Tuple[str, str], Optional[str]] = {}       # pyreview B Performance: one locate per cited passage
    rows, row_specs = 0, 0
    for k, sentence in enumerate(a["sentences"], 1):
        cells = row_cells(sentence)
        is_row = cells is not None
        rows += is_row
        for j, text in enumerate([sentence] if cells is None else cells):
            for n in citation_numbers(sentence):
                for r in by_n.get(n, []):
                    sid = r["source_id"]
                    key = (k, j, sid)
                    if key in seen:
                        seen[key]["citations"].append(n)
                        continue
                    if sid not in corpus.by_sid:
                        unlocated.append(_unlocated(k, r, "source not in the corpus"))
                        continue
                    pkey = (sid, r["cited_text"])
                    if pkey not in phrases:
                        phrases[pkey] = distinctive_phrase(corpus, sid, r["cited_text"])
                    phrase = phrases[pkey]
                    if phrase is None:
                        unlocated.append(_unlocated(k, r, "no window of the cited passage locates uniquely in the source"))
                        continue
                    spec = _spec(corpus, k, text, phrase, r, cache)
                    seen[key] = spec
                    specs.append(spec)
                    row_specs += is_row
    for spec in specs:
        spec["citations"] = list(dict.fromkeys(spec["citations"]))
    health = a.get("grounding") or grounding_health(corpus, refs, a.get("answer") or "")
    return {"ask": aid, "round": a.get("round"), "phase": a.get("phase"), "claims": specs, "unlocated": unlocated,
            "draft": {"generated_at": now(), "references": len(refs), "specs": len(specs), "unlocated": len(unlocated),
                      "at_quote_bar": sum(1 for s in specs if (s.get("coverage") or 0) >= lint.QUOTE_COVERAGE_MIN),
                      "row_shaped": {"rows": rows, "specs": row_specs},
                      "grounding": health,
                      "note": "A draft, never graded and never imported by the tool: prune the specs you will use, "
                              "correct each text to the proposition you assert, then `claim import --file` and "
                              "`claim grade C<n> G`. A spec whose `coverage` is under the quote-coverage bar carries "
                              "more than its find: narrow the text to what the find says, or widen the find. Extra "
                              "keys (citations, coverage, region, reference) are ignored by the import."}}


def render_draft_summary(doc: dict, path: str) -> str:
    """What `claim draft` prints: the counts, the grounding line and the import command with the path it wrote."""
    d = doc["draft"]
    bar = d.get("at_quote_bar", 0)
    rows = d.get("row_shaped") or {}
    row_line = (f"; row-shaped: {rows['rows']} rows -> {rows['specs']} specs (one per cell with {CELL_MIN_WORDS}+ content words)"
                if rows.get("rows") else "")
    return (f"draft {doc['ask']}: {d['specs']} spec(s) over {d['references']} references -> {path}; {d['unlocated']} "
            f"unlocated (listed in the file); {bar} reach the quote-coverage bar ({lint.QUOTE_COVERAGE_MIN:.2f}), "
            f"{d['specs'] - bar} carry more than their find and need narrowing (each spec's `coverage`){row_line}\n  "
            f"{health_line(d['grounding'])}\n  next: prune and correct the text, then `claim import --file {path}` "
            "and grade each claim")


def parse_raw_answer(data: bytes) -> Optional[dict]:
    """The `notebooklm ask --json` document in an answer file, or None for plain text."""
    try:
        parsed = json.loads(decode(data))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str) else None
