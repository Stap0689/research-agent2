#!/usr/bin/env python3
"""evidence_worker.py -- worker job ingest (plan 0006, the orchestrator never judges; Phase A transport + EVAL, Phase B
CLAIMS + DISPOSE).

A worker (a fresh-context Explore subagent spawned exactly like a witness: `RA2-WITNESS v1` prompt, frozen paged brief,
proof of read, model pin) returns DATA, never PASS/FAIL. `evidence_verdict.ingest` proves the run on its manifest
(`_header`: the exact prompt render, the earliest-sibling rule, the proof of read, the pin, the JSON binding) and, for a
manifest in a WORKER role, hands off here. `ingest_job` writes one job record `J<n>` in `flow.jobs` (the data twin of
a verdict, with every transport field a verdict carries) and applies the worker's output through the registry's own
verbs, inside the same gate transition, with the same lint and caps the actor had (R2, R3): a section, row or entry
that fails validation is rejected with the tool's own message and listed on the job, never silently fixed; the job's
`result` is APPLIED, PARTIAL or REFUSED.

A job never locks, FAILs, contests or disputes an item, never counts as an in-round cycle and never moves an exit
streak (R4); its run and tokens enter the alarm tally from Phase C. A procedurally refused worker (no proof of read,
off the pin, prose) is a REFUSED job that applied nothing; its manifest is INGESTED, so the next build is a fresh job.
Every write carries `by="worker J<n>"` (`Registry._record`): an event with no `by` is the actor's own judgment, which
`report` counts (Phase C) and nothing blocks (R6). A job is bound into the chain by its `job-ingest` flow event and the
head anchor, and (Phase C, tracker 0018 a-13) written to the verdict anchor before the save as a verdict is
(`witness_state.record_job_anchor`), so a job appended by hand is refused at the next transition.

The ASK worker's output has two sections. EVAL (Phase A): the five checks, new thin-spot leads, misreadings. CLAIMS
(Phase B): one row per drafted spec the worker keeps, laid over the stage spec frozen in the manifest, prepared and
linted exactly as `claim import` prepares a staging row (`lint_accept` is never consulted), added and graded; a row
that fails is rejected with the tool's message and the job is PARTIAL, and `manifest build --ask-job A<n> --rejects
J<k>` rebuilds a CLAIMS-only shard over those rows. The DISPOSE worker's output (Phase B) is one list of
dispositions over the open round's leads, each applied through `dispose_lead` with the CLI's field rules; BOUNDARY
creates and grades an ABSENCE claim through `prepare_claim`, `run_absence`, `set_absence`, `dispose_hit` and
`grade_claim`, every input validated before the first write. The REMEDIATE worker's output (Phase C) is one list of
fixes over the FAILED items it re-read whole, one of seven actions each (`fs.REMEDIATE_ACTIONS`): a claim is regraded,
split, retired or retired for one prepared successor; an ask gets its whole eval rewritten (the EVAL section's plan and
write); a lead is re-disposed (one DISPOSE entry) or retired for a successor; `contest` writes nothing and is recorded
so the next `--remediate` build carries `--contest`. Every fix is validated before the first write. The COVER worker's
output (plan 0006 H3) is one entry per thread of a mapped phase, COVERED with scoped non-ABSENCE claims, BOUNDARY with a
scoped BOUNDARY lead, or OPEN with a why; the backings are written as one territory version
(`evidence_territory.propose_many`) and the threads left unbacked are recorded for row 16's chase rounds.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import evidence_alarm as alarm
import evidence_claims as cl
import evidence_escalation as es
import evidence_flow_state as fs
import evidence_lint as lint
import evidence_prepare as pr
import evidence_territory as tt
import evidence_transcript as tr
import witness_state as ws
from evidence_corpus import Corpus, SpanError, select_span
from evidence_flow_state import (REMEDIATE_ACTIONS, SECTION_CLAIMS, SECTION_COVER,
                                 SECTION_DISPOSE, SECTION_EVAL, SECTION_REMEDIATE, EscalationKind, Role, ThreadStatus)
from evidence_io import Refused, Usage, now
from evidence_prepare import relocate_segments
from evidence_schema import (EVAL_TEXT_FIELDS, PREMISE_KINDS, STATUS_ACTIVE, AbsenceResult, ClaimKind, FindingKind, Grade,
                             HitDisposition, LeadDisposition, absence_result, is_locked, parse_enum)
from evidence_store import Registry
from evidence_transcript import WitnessRun

# Plan 0006 J (G6 I-2): no text field of a worker's output has a length cap; `_text` checks presence only.
# What an ASK worker's claim row may carry over its stage spec (plan 0006 B1); anything else is rejected by name.
ROW_KEYS = frozenset({"spec", "kind", "sid", "find", "occurrence", "gaps", "sentences", "text", "grade", "note",
                      "value", "attributed_to", "needle", "mode"})
ROW_FORBIDDEN = {"lint_accept": "a worker never overrides the lint", "successor_of": "a successor is a REMEDIATE matter",
                 "premises": "an ASK worker drafts no inference", "unlock": "a worker never unlocks",
                 "allow_fuzzy": "a worker takes the span the tool locates exactly",
                 "searched": "an ASK worker writes no absence note", "notes": "a row carries one `note`",
                 "ask": "the origin comes from the stage", "round": "the origin comes from the stage",
                 "phase": "the origin comes from the stage"}
# What a DISPOSE worker's entry may carry (plan 0006 B3).
ENTRY_KEYS = frozenset({"lead", "kind", "round", "ask", "claims", "cap", "reason", "searched", "absence_claim"})
ABSENCE_KEYS = frozenset({"claim", "text", "needles", "name_word", "name_words", "hits"})
HIT_KEYS = frozenset({"key", "sid", "find", "occurrence", "disposition", "note"})   # occurrence: plan 0006 J (A-8)
# What a COVER worker's thread entry may carry (plan 0006 H3).
COVER_KEYS = frozenset({"label", "status", "claims", "lead", "why"})
FINDING_KEYS = frozenset({"text", "kind", "supports", "against", "load_bearing", "cap"})   # plan 0006 K (K-10)


def _by(jid: str) -> str:
    return f"worker {jid}"


def _repeat_refusal(reg: Registry, m: dict) -> bool:
    """Whether the most recent earlier build of this role over the same item had its job REFUSED (the witness rule of
    `evidence_verdict._repeat_refusal`, over jobs): a second refusal in a row is marked, `flow next` (Phase D) prints
    the STEER hint on the third. A job costs no cycle either way (R4)."""
    item = fs.job_item(m)

    def build_of(j: dict) -> object:
        return (reg.flow["manifests"].get(j["manifest"]) or {}).get("manifest", {}).get("build")
    earlier = [j for _, j in fs.jobs_in_order(reg.flow)
               if j.get("role") == m["role"] and j.get("item") == item and build_of(j) != m.get("build")]
    if not earlier:
        return False
    previous = build_of(earlier[-1])
    return any(j.get("result") == fs.JOB_REFUSED for j in earlier if build_of(j) == previous)


def _result(results: Dict[str, str], applied: Dict[str, object]) -> str:
    """APPLIED when every section applied whole, REFUSED when none applied anything, else PARTIAL (a section that
    applied some rows and rejected others reports PARTIAL itself)."""
    values = set(results.values())
    if not values:
        return fs.JOB_PARTIAL if applied else fs.JOB_REFUSED
    if values == {fs.JOB_REFUSED}:
        return fs.JOB_REFUSED
    return fs.JOB_APPLIED if values == {fs.JOB_APPLIED} else fs.JOB_PARTIAL


def _refuse(rejected: List[dict], problem: str, section: str = SECTION_EVAL, **detail: object) -> str:
    """List one rejection of a whole section and return the section's result."""
    rejected.append({"section": section, "problem": problem, **detail})
    return fs.JOB_REFUSED


def _text(value: object, what: str) -> Tuple[Optional[str], Optional[str]]:
    """(the string, None) or (None, the problem) for one text field of the worker's output: present and non-empty.
    No length cap (plan 0006 J, G6 I-2: 11 fields in 9 jobs were refused for 1-2 characters and re-spawned whole)."""
    if not isinstance(value, str) or not value.strip():
        return None, f"{what} must be a non-empty string"
    return value, None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_sentence_number(a: dict, s: object) -> bool:
    """Whether `s` is a sentence number of the ask (a JSON integer, not a bool, within 1..n)."""
    return _is_int(s) and 1 <= s <= len(a["sentences"])


# --------------------------------------------------------------------------- the EVAL section


def _eval_shape_problem(out: dict, a: dict) -> Optional[str]:
    """Why the EVAL section is not the shape the brief asked for, before any store check: the four text fields, the
    thin_spots object (existing lead ids, new leads with text), the misreadings list. Named by key, never fixed."""
    ev = out.get("eval")
    if not isinstance(ev, dict):
        return "eval must be an object with sufficiency, grounding, contradiction and phase_fit"
    missing = [k for k in EVAL_TEXT_FIELDS if not isinstance(ev.get(k), str)]
    if missing:
        return f"eval is missing text for {missing}"
    ts = out.get("thin_spots")
    if not isinstance(ts, dict) or not isinstance(ts.get("existing", []), list) or not isinstance(ts.get("new", []), list):
        return "thin_spots must be an object with `existing` (lead ids) and `new` (leads to add) lists"
    for i, ld in enumerate(ts.get("new") or [], 1):
        if not isinstance(ld, dict):
            return f"thin_spots.new[{i}] must be an object with text"
        _, problem = _text(ld.get("text"), f"thin_spots.new[{i}].text")
        if problem:
            return problem
        sentences = ld.get("sentences")
        if sentences is not None and not isinstance(sentences, list):
            return f"thin_spots.new[{i}].sentences must be a list of sentence numbers"
        bad = [s for s in sentences or [] if not _is_sentence_number(a, s)]
        if bad:
            return f"thin_spots.new[{i}].sentences {bad} are not sentence numbers of {a['id']} (1..{len(a['sentences'])})"
    if not isinstance(out.get("misreadings", []), list):
        return "misreadings must be a list"
    return None


def _misreading(corpus: Corpus, mr: object, a: dict) -> Tuple[Optional[dict], Optional[str]]:
    """(the misreading as stored, None) or (None, why it is dropped): a sentence number of the ask, a problem under the
    cap, and segments that re-locate (`relocate_segments`, the witness FAIL rule; a misreading is a claim about corpus
    text and carries at least one locating segment). What is stored is exactly what re-located: an `occurrence` that
    `relocate_segments` did not honour (not a positive int) is not kept."""
    if not isinstance(mr, dict):
        return None, "a misreading must be an object with sentence, problem and evidence"
    s = mr.get("sentence")
    if not _is_sentence_number(a, s):
        return None, f"sentence {s!r} is not a sentence number of {a['id']} (1..{len(a['sentences'])})"
    problem_text, problem = _text(mr.get("problem"), f"misreadings[sentence {s}].problem")
    if problem:
        return None, problem
    evidence = mr.get("evidence")
    if evidence is not None and not isinstance(evidence, dict):
        return None, f"misreadings[sentence {s}].evidence must be an object with a segments list"
    segments = (evidence or {}).get("segments")
    located, why = relocate_segments(corpus, segments)
    if why:
        return None, f"misreadings[sentence {s}]: evidence {why}"
    if located == 0:
        return None, f"misreadings[sentence {s}]: a misreading is a claim about corpus text and carries no segment that locates"
    kept = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        entry = {"sid": seg.get("sid"), "find": seg.get("find")}
        occ = seg.get("occurrence")
        if _is_int(occ) and occ > 0:
            entry["occurrence"] = occ
        kept.append(entry)
    return {"sentence": s, "problem": problem_text, "evidence": {"segments": kept}}, None


def _kept_misreadings(corpus: Corpus, out: dict, a: dict, rejected: List[dict], section: str = SECTION_EVAL
                      ) -> Tuple[List[dict], int]:
    """(the misreadings whose segments re-locate, how many were dropped); every dropped one is listed on the job."""
    kept: List[dict] = []
    dropped = 0
    for mr in out.get("misreadings") or []:
        stored, why = _misreading(corpus, mr, a)
        if stored is None:
            dropped += 1
            rejected.append({"section": section, "misreading": mr.get("sentence") if isinstance(mr, dict) else None,
                             "problem": why})
        else:
            kept.append(stored)
    return kept, dropped


def _eval_plan(reg: Registry, corpus: Corpus, a: dict, out: dict, rejected: List[dict], section: str = SECTION_EVAL
               ) -> Tuple[Optional[dict], Optional[str]]:
    """The EVAL section validated whole, pure (nothing written): the shape, then the store's own `eval_problem` on the
    record with the existing thin spots, then the ask's status and lock, then the misreadings whose segments re-locate
    (a non-locating one is dropped and listed, never refuses the section). (plan, None) or (None, why)."""
    problem = _eval_shape_problem(out, a)
    if problem:
        return None, problem
    ts = out["thin_spots"]
    existing = [str(x) for x in ts.get("existing") or []]
    record = {k: out["eval"].get(k) for k in EVAL_TEXT_FIELDS}
    record["thin_spots"] = existing
    problem = reg.eval_problem(record)
    if problem:
        return None, problem
    if a.get("status") != STATUS_ACTIVE:
        return None, f"ask {a['id']} is {a.get('status')}; retired items are immutable"
    if is_locked(a):
        return None, f"{a['id']} is locked (a witness PASSed exactly this content); a worker never unlocks"
    kept, dropped = _kept_misreadings(corpus, out, a, rejected, section)
    return {"record": record, "new": [str(ld["text"]) for ld in ts.get("new") or []], "kept": kept, "dropped": dropped}, None


def _write_eval(reg: Registry, a: dict, plan: dict, by: str, except_build: Optional[str], lids: List[str]) -> dict:
    """Write a validated EVAL plan: one lead per new thin spot (fixes tracker 0017 p-4: the gap sentences G4 never
    logged; appended to `lids` as they land, so a refusal between the two writes names them), then the eval through
    `set_ask_eval` with the full thin-spot list and the kept misreadings. Returns the applied record."""
    for text in plan["new"]:
        lids.append(reg.add_lead(text, a.get("round"), by=by)["id"])
    record = dict(plan["record"], thin_spots=plan["record"]["thin_spots"] + lids)
    a = reg.set_ask_eval(a["id"], record, by=by, misreadings=plan["kept"], except_build=except_build)
    return {"ask": a["id"], "hash": a["hash"][:12], "thin_spots": record["thin_spots"], "leads_added": list(lids),
            "misreadings": len(plan["kept"]), "misreadings_dropped": plan["dropped"]}


def _apply_eval_section(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict,
                        applied: Dict[str, object], rejected: List[dict]) -> str:
    """The EVAL section: validated whole before any write (`_eval_plan`), then written (`_write_eval`). Returns APPLIED
    or REFUSED; a cap overrun refuses with the store's message and writes nothing. A shape the checks did not foresee is
    a REFUSED section too, with any lead already added named, never a traceback that leaves the manifest open (pyreview
    0006 A THREAT-1)."""
    aid = str((m.get("job") or {}).get("ask"))
    a = reg.get_ask(aid)
    lids: List[str] = []
    try:
        plan, problem = _eval_plan(reg, corpus, a, out, rejected)
        if problem:
            return _refuse(rejected, problem)
        applied[SECTION_EVAL] = _write_eval(reg, a, plan, _by(jid), m.get("build"), lids)
    except (Usage, Refused, TypeError, ValueError, KeyError) as exc:      # the store's rule, or a shape not foreseen above
        return _refuse(rejected, f"{type(exc).__name__}: {exc}", leads_added=lids)
    return fs.JOB_APPLIED


# --------------------------------------------------------------------------- the CLAIMS section (plan 0006 B1)


def _row_problem(row: object, specs: Dict[int, dict], seen: set) -> Optional[str]:
    """Why a claim row is not the shape the brief asked for: an object naming a `spec` of this shard once, carrying
    only row fields (the forbidden ones are named with why), with a `grade`."""
    if not isinstance(row, dict):
        return "a claim row must be an object with spec, grade and the fields it corrects"
    n = row.get("spec")
    if not _is_int(n) or n not in specs:
        return f"spec {n!r} is not a spec of this shard ({sorted(specs)})"
    if n in seen:
        return f"spec {n} appears in two rows; one row per spec"
    extra = sorted(set(row) - ROW_KEYS)
    if extra:
        return "; ".join(f"`{k}`: {ROW_FORBIDDEN.get(k, 'not a row field')}" for k in extra)
    if not isinstance(row.get("grade"), str):
        return f"spec {n}: a row carries its grade (you grade every claim you propose)"
    return None


def _row_grade(merged: dict, row: dict) -> Tuple[Optional[Grade], Optional[str]]:
    """(the grade, None) or (None, why): the closed vocabulary, never PENDING, and the store's kind rules, checked
    before anything is written (`Registry.grade_kind_problem`). ABSENCE and inference kinds are not an ASK worker's."""
    try:
        kind = parse_enum(ClaimKind, str(merged.get("kind", "")), "kind")
        grade = parse_enum(Grade, str(row.get("grade")), "grade")
    except Usage as exc:
        return None, str(exc)
    if kind == ClaimKind.ABSENCE:
        return None, "ABSENCE claims belong to the DISPOSE worker's BOUNDARY path, never to an ASK job"
    if kind in PREMISE_KINDS:
        return None, f"an ASK worker drafts no {kind} (a REMEDIATE job or the actor registers inferences)"
    if grade == Grade.PENDING:
        return None, "PENDING is not a grade a worker gives; grade the span (or UNTESTABLE)"
    problem = Registry.grade_kind_problem(kind, grade)
    return (None, problem) if problem else (grade, None)


_LINT_OVERRIDE_TAIL = re.compile(r"\. To import it anyway add lint_accept: \[[^\]]*\] to the spec; the override is recorded "
                                 r"on the claim and shown to the witness")
_LINT_SEARCHED_TAIL = re.compile(r"; run `evidence\.py search \\?\"<phrase>\\?\"` over the whole corpus and pass --searched "
                                 r"S<n>, or back the item with an ABSENCE claim's record")


def worker_lint_text(problem: str) -> str:
    """The lint's refusal as a worker can act on it (plan 0006 J, A-1). The lint's own text is written for the actor
    and prescribes `lint_accept` and `--searched S<n>`, both fields a worker row may not carry (`ROW_FORBIDDEN`); G6
    rebuild workers obeyed the text and were rejected by name, and the row was lost. The actor path keeps the lint's
    text (`claim add` may pass them); here the two tails say what a worker can do."""
    s = _LINT_OVERRIDE_TAIL.sub(". A worker never overrides the lint: narrow the text to what the find says, widen the "
                                "find to carry the text, or prune the spec with why", problem)
    s = _LINT_SEARCHED_TAIL.sub("; an ASK worker writes no absence note: drop the absence wording from the text or note "
                                "(say what the span says), or prune the spec; an absence belongs to the DISPOSE worker's "
                                "BOUNDARY path", s)
    return s


def _merge_row(stage: dict, spec: dict, row: dict) -> dict:
    """The claim spec a row stands for: the stage document's defaults (ask, round, phase) under the frozen spec, the
    row's own fields over it (`claim import`'s merge), the row's `note` as the spec's one note; the draft-only keys
    (`coverage`, `region`, `citations`, `reference`, `index`, `rejected`) ride along and `prepare_claim` ignores them."""
    defaults = {k: stage[k] for k in ("ask", "round", "phase") if k in stage}
    over = {k: v for k, v in row.items() if k not in ("spec", "grade", "note")}
    merged = dict(cl.merge_spec(defaults, spec), **over)
    if "find" in row and "gaps" not in row:
        # plan 0006 F4 (G5 E-1): the draft's `gaps` belong to its own multi-part find; a row that re-finds without
        # naming gaps starts from none (28 one-part rows were rejected for the draft's junction class)
        merged.pop("gaps", None)
    if "text" not in row and str(merged.get("kind", "")).upper() == ClaimKind.QUOTE:
        # plan 0006 I-5 (G6 J37/J38): a QUOTE's text is its located span; the draft's text came from the answer
        # sentence, so a find-only row kept it and was refused with "Pass only --find" on every rebuild
        merged.pop("text", None)
    new_sid, old_sid = str(row.get("sid") or ""), str(spec.get("sid") or "")
    if new_sid and old_sid and not (new_sid.startswith(old_sid) or old_sid.startswith(new_sid)) \
            and "attributed_to" not in row:
        # plan 0006 J (A-19, the F4 rule): the draft's `attributed_to` was located in the draft's source; a row that
        # moves the claim to another source names the name that source credits, or the kind rule says so by name
        merged.pop("attributed_to", None)
    if row.get("note") is not None:
        merged["notes"] = [row["note"]]
    return merged


def _prepare_rows(reg: Registry, corpus: Corpus, m: dict, a: dict, out: dict, rejected: List[dict]
                  ) -> List[Tuple[int, dict, Grade, Optional[str]]]:
    """Every claim row prepared, pure (nothing written): [(spec index, prepared claim, grade, note)]; every row that
    fails the shape, the origin, the grade rule or `prepare_claim` (the span, the kind payload, the lint, by name) is
    listed on the job with the tool's message."""
    stage = (m.get("job") or {}).get("stage") or {}
    specs = {s["index"]: s for s in stage.get("claims") or [] if _is_int(s.get("index"))}
    seen: set = set()
    prepared: List[Tuple[int, dict, Grade, Optional[str]]] = []
    for i, row in enumerate(out.get("claims") or [], 1):
        problem = _row_problem(row, specs, seen)
        n = row.get("spec") if isinstance(row, dict) else None
        merged: dict = {}
        if problem is None:
            seen.add(n)
            merged = _merge_row(stage, specs[n], row)
            bad = [s for s in (merged.get("sentences") or []) if not _is_sentence_number(a, s)]
            if bad:
                problem = f"spec {n}: sentences {bad} are not sentence numbers of {a['id']} (1..{len(a['sentences'])})"
            elif not merged.get("sentences"):
                # plan 0006 J (A-10): `sentences: []` or null was accepted and then blocked the round's close ("names
                # ask A1 but no sentences"), a dead end no worker reached
                problem = (f"spec {n}: a claim of {a['id']} names the answer sentence(s) it stands for; `sentences` is "
                           "empty (keep the spec's sentences, or name the right ones)")
        grade: Optional[Grade] = None
        if problem is None:
            grade, problem = _row_grade(merged, row)
        note = (merged.get("notes") or [None])[0]
        if problem is None and note is not None:
            _, problem = _text(note, f"spec {n}: note")
            problem = problem or lint.absence_note_problem(note, [], False)
        if problem is None:
            try:
                claim = pr.prepare_claim(reg, corpus, merged)
            except (Usage, Refused, SpanError) as exc:
                problem = f"spec {n}: {type(exc).__name__}: {exc}"
            else:
                problem = _duplicate_problem(reg, a["id"], claim, n) or _in_job_duplicate(prepared, claim, n)
                if problem is None:
                    prepared.append((n, claim, grade, note))
                    continue
        if problem is not None:
            problem = worker_lint_text(problem)
        rejected.append({"section": SECTION_CLAIMS, "row": i, "spec": n if _is_int(n) else None, "problem": problem})
    return prepared


def _claim_key(claim: dict) -> tuple:
    return (tuple(sorted(claim["origin"].get("sentences") or [])),
            tuple((s.get("sid"), s.get("start"), s.get("end")) for s in claim.get("segments") or []))


def _in_job_duplicate(prepared: List[Tuple[int, dict, Grade, Optional[str]]], claim: dict, n: object) -> Optional[str]:
    """Why a prepared row duplicates an earlier row of the same job (plan 0006 J, A-5: two rows of one job on the same
    sentences and span both committed; `_duplicate_problem` sees only what is already in the registry)."""
    key = _claim_key(claim)
    for m, other, _, _ in prepared:
        if _claim_key(other) == key:
            return f"spec {n}: duplicate of spec {m} in this job (the same sentences and segments)"
    return None


def _duplicate_problem(reg: Registry, aid: str, claim: dict, n: object) -> Optional[str]:
    """Why a prepared row is a duplicate (plan 0006 F3, G5 E-5: 38 A4 claims imported twice after a full rebuild): an
    active claim of the same ask already carries the same origin sentences and the same located segments."""
    key = _claim_key(claim)
    for cid, c in sorted(reg.claims.items(), key=lambda kv: fs.id_order(kv[0])):
        origin = c.get("origin") or {}
        if c.get("status") != STATUS_ACTIVE or origin.get("ask") != aid:
            continue
        if key == _claim_key(c):
            return f"spec {n}: duplicate of {cid} (already committed on {aid} with the same sentences and segments)"
    return None


def _pruned(out: dict, m: dict, claimed: set, rejected: List[dict]) -> List[int]:
    """The spec indices the worker pruned, each with a why under the cap; an entry naming no spec of this shard, a spec
    also claimed, or no why is listed on the job and not counted."""
    specs = {s["index"] for s in ((m.get("job") or {}).get("stage") or {}).get("claims") or [] if _is_int(s.get("index"))}
    out_: List[int] = []
    for i, p in enumerate(out.get("pruned") or [], 1):
        n = p.get("spec") if isinstance(p, dict) else None
        if not isinstance(p, dict) or not _is_int(n) or n not in specs:
            problem: Optional[str] = f"pruned[{i}] names spec {n!r}, not a spec of this shard"
        elif n in claimed:
            problem = f"pruned[{i}]: spec {n} is also a claim row; a spec is kept or pruned, not both"
        else:
            _, problem = _text(p.get("why"), f"pruned[{i}].why")
        if problem:
            rejected.append({"section": SECTION_CLAIMS, "pruned": i, "spec": n if _is_int(n) else None, "problem": problem})
        else:
            out_.append(n)
    return out_


def _apply_claims_section(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict,
                          applied: Dict[str, object], rejected: List[dict]) -> Optional[str]:
    """The CLAIMS section (plan 0006 B1): every row prepared first, pure, through `prepare_claim` with the lint as
    `claim import` runs it (`lint_accept` is never consulted: a row that names it is rejected by name), the grade
    checked against the store's kind rules; then every prepared row is added and graded with `by`. A rejected row is
    listed with the tool's message and the section is PARTIAL (REFUSED when no row committed); `--rejects J<k>`
    rebuilds a CLAIMS-only shard over them. Specs neither claimed nor pruned are listed as `unaddressed`. A section
    with no row, no prune and no rejection did nothing and takes no part in the job's result (None): a sentence with
    no claim is no fault, the actor registers what it will use (plan 0003 B1)."""
    job = m.get("job") or {}
    aid = str(job.get("ask"))
    a = reg.get_ask(aid)
    if not isinstance(out.get("claims", []), list) or not isinstance(out.get("pruned", []), list):
        return _refuse(rejected, "claims and pruned must be lists", SECTION_CLAIMS)
    if a.get("status") != STATUS_ACTIVE:
        return _refuse(rejected, f"ask {aid} is {a.get('status')}; retired items take no claims", SECTION_CLAIMS)
    before = len(rejected)
    prepared = _prepare_rows(reg, corpus, m, a, out, rejected)
    pruned = _pruned(out, m, {n for n, _, _, _ in prepared}, rejected)
    committed: List[str] = []
    grades: Dict[str, str] = {}
    try:
        for n, claim, grade, note in prepared:
            c = reg.add_claim(claim, by=_by(jid))
            reg.grade_claim(c["id"], grade, note, by=_by(jid))
            committed.append(c["id"])
            grades[c["id"]] = str(grade)
    except (Usage, Refused, TypeError, ValueError, KeyError) as exc:      # the store's rule past the pure checks
        return _refuse(rejected, f"{type(exc).__name__}: {exc}", SECTION_CLAIMS, claims_added=committed)
    indices = {s["index"] for s in (job.get("stage") or {}).get("claims") or [] if _is_int(s.get("index"))}
    # A rejected claim row is addressed (the `--rejects` rebuild covers it); a rejected prune entry left its spec open.
    addressed = {n for n, _, _, _ in prepared} | set(pruned) | {r["spec"] for r in rejected[before:]
                                                                 if "row" in r and _is_int(r.get("spec"))}
    rows = len(out.get("claims") or [])
    row_rejects = sum(1 for r in rejected[before:] if "row" in r)
    applied[SECTION_CLAIMS] = {"ask": aid, "committed": committed, "grades": grades, "rows": rows,
                               "rejected": row_rejects, "pruned": pruned, "unaddressed": sorted(indices - addressed),
                               "specs": job.get("specs"), "rejects_of": job.get("rejects")}
    if not rows and not pruned and len(rejected) == before:
        return None
    if rows and not committed:
        return fs.JOB_REFUSED
    return fs.JOB_PARTIAL if row_rejects or len(rejected) > before + row_rejects else fs.JOB_APPLIED


# --------------------------------------------------------------------------- the DISPOSE worker (plan 0006 B3)


class _Plan:
    """One validated disposition entry, ready to write: the lead, the disposition dict as `cmd_lead_dispose` builds
    it, the searches it cites, and (BOUNDARY) the absence claim to create or complete."""

    def __init__(self, lid: str, disposition: dict, searched: List[str], absence: Optional[dict]):
        self.lid, self.disposition, self.searched, self.absence = lid, disposition, searched, absence


def _entry_shape_problem(e: object, in_scope: List[str], seen: set) -> Optional[str]:
    if not isinstance(e, dict):
        return "a disposition entry must be an object with lead and kind"
    lid = e.get("lead")
    if lid not in in_scope:
        return f"lead {lid!r} is not a lead of this job ({in_scope})"
    if lid in seen:
        return f"{lid} appears in two entries; one disposition per lead"
    extra = sorted(set(e) - ENTRY_KEYS)
    if extra:
        return f"{lid}: {extra} are not entry fields ({sorted(ENTRY_KEYS)})"
    return None


def _disposition_of(e: dict, n: int) -> Tuple[Optional[dict], Optional[str]]:
    """The disposition dict an entry stands for, built as `cmd_lead_dispose` builds it (the required field per kind,
    the optional cap and reason, CHASED's ask or claims), or why not. CHASED defaults to this round; DEFERRED must name
    a later round (`lead_problems` blocks the close on a lead deferred to this round or earlier)."""
    lid = e["lead"]
    try:
        kind = parse_enum(LeadDisposition, str(e.get("kind")), "disposition")
    except Usage as exc:
        return None, f"{lid}: {exc}"
    if kind == LeadDisposition.OPEN:
        return None, f"{lid}: OPEN is no disposition; every lead of the round leaves OPEN"
    d: Dict[str, object] = {"kind": str(kind)}
    if kind == LeadDisposition.CHASED:
        d["round"] = e.get("round", n)
        if e.get("ask") is not None:
            d["ask"] = str(e["ask"])
        if e.get("claims") is not None:
            if not isinstance(e["claims"], list) or not all(isinstance(c, str) for c in e["claims"]):
                return None, f"{lid}: CHASED `claims` is a list of claim ids"
            d["claims"] = list(e["claims"])
        if bool(d.get("ask")) == bool(d.get("claims")):      # the store's rule, said before any write
            return None, f"{lid}: CHASED names exactly one of `ask` (an ask of the round) or `claims` (active claims of it)"
    elif kind == LeadDisposition.DEFERRED:
        r = e.get("round")
        if not _is_int(r) or r <= n:
            return None, (f"{lid}: DEFERRED names the later round that will chase it (an integer over {n}); a lead "
                          f"deferred to round {r!r} would block round {n}'s close")
        d["round"] = r
    elif kind == LeadDisposition.BOUNDARY:
        d["claim"] = None                         # filled by the BOUNDARY path once the absence claim exists
    for field in ("cap", "reason"):
        if field in e and e[field] is not None:
            value, problem = _text(e[field], f"{lid}: {field}")
            if problem:
                return None, problem
            d[field] = value
    for field in cl.DISPOSITION_NEEDS[kind]:
        if d.get(field) in (None, "") and kind != LeadDisposition.BOUNDARY:
            return None, f"{lid}: disposition {kind} needs `{field}`"
    return d, None


def _hit_keys_of(corpus: Corpus, record: dict, h: object) -> Tuple[List[str], Optional[str]]:
    """The keys of the record hits a worker's hit names: by `key` (one), or by a `sid` + `find` phrase that locates in
    that source (every record hit its span overlaps: the main needle and its sub-needles hit the same passage under
    different keys, and one phrase over the passage disposes them all); or why none does."""
    if not isinstance(h, dict):
        return [], "a hit must be an object with sid and find (or key), disposition and an optional note"
    extra = sorted(set(h) - HIT_KEYS)
    if extra:
        return [], f"hit carries {extra}, not hit fields ({sorted(HIT_KEYS)})"
    hits = record.get("hits") or []
    if h.get("key") is not None:
        if any(x["key"] == h["key"] for x in hits):
            return [str(h["key"])], None
        return [], f"no hit {h['key']!r} in the absence record (keys: {[x['key'] for x in hits][:12]})"
    if not isinstance(h.get("sid"), str) or not isinstance(h.get("find"), str):
        return [], "a hit names its record hit by `key`, or by `sid` and a `find` phrase that locates in that source"
    occ = h.get("occurrence")
    try:
        sid = corpus.resolve_sid(h["sid"])
        span, _ = select_span(corpus, sid, h["find"], occ if _is_int(occ) and occ > 0 else None)
    except (SpanError, Usage, Refused) as exc:
        return [], (f"hit {h['sid']} {h['find']!r} does not locate: {exc} (widen the find with the words around the hit, "
                    "or give `occurrence`)")
    keys = [str(x["key"]) for x in hits if x["sid"] == sid and x["start"] < span.end and span.start < x["end"]]
    if keys:
        return keys, None
    return [], f"hit {h['sid']} {h['find']!r} locates at {span.start}-{span.end} but overlaps no hit of the record"


def _hit_dispositions(corpus: Corpus, record: dict, hits: object) -> Tuple[Dict[str, dict], Optional[str]]:
    """{record hit key: {disposition, note, at}} from a worker's hits list, or why not (an unmatched hit, an unknown
    disposition, OTHER without a note)."""
    if hits is None:
        return {}, None
    if not isinstance(hits, list):
        return {}, "absence_claim.hits must be a list"
    out: Dict[str, dict] = {}
    for h in hits:
        keys, problem = _hit_keys_of(corpus, record, h)
        if problem:
            return {}, problem
        try:
            disposition = parse_enum(HitDisposition, str(h.get("disposition")), "disposition")
        except Usage as exc:
            return {}, f"hit {keys[0]}: {exc}"
        note = h.get("note")
        if note is not None:
            note, problem = _text(note, f"hit {keys[0]}: note")
            if problem:
                return {}, problem
        if disposition == HitDisposition.OTHER and not note:
            return {}, f"hit {keys[0]}: disposition OTHER needs a note"
        for key in keys:
            out[key] = {"disposition": str(disposition), "note": note, "at": now()}
    return out, None


def _absence_plan(reg: Registry, corpus: Corpus, e: dict, rnd: dict) -> Tuple[Optional[dict], Optional[str]]:
    """The BOUNDARY path, validated pure (plan 0006 B3): the ABSENCE claim to create (`text`, prepared through
    `prepare_claim`) or to complete (`claim`, an active ABSENCE claim), its full-corpus record (`run_absence`, or the
    one the claim carries), the worker's hit dispositions matched to the record's hits, and the result they give: only
    ABSENT or HITS-DISPOSED grades ABSENT. Anything else is why the entry is rejected, with the undisposed hits named
    so the next job can dispose them; nothing is written here."""
    lid = e["lead"]
    ac = e.get("absence_claim")
    if not isinstance(ac, dict):
        return None, f"{lid}: BOUNDARY carries `absence_claim` (text + hits for a new claim, or claim C<n> for an existing one)"
    extra = sorted(set(ac) - ABSENCE_KEYS)
    if extra:
        return None, f"{lid}: absence_claim carries {extra}, not absence fields ({sorted(ABSENCE_KEYS)})"
    plan: Dict[str, object] = {"lid": lid}
    try:
        if ac.get("claim") is not None:
            c = reg.get_claim(str(ac["claim"]))
            if c.get("kind") != ClaimKind.ABSENCE:
                return None, f"{lid}: BOUNDARY needs an ABSENCE claim; {c['id']} is {c['kind']}"
            if is_locked(c):
                return None, f"{lid}: {c['id']} is locked; a worker never unlocks it"
            plan["cid"], text = c["id"], c["text"]
            record = c.get("absence")
        else:
            text, problem = _text(ac.get("text"), f"{lid}: absence_claim.text")
            if problem:
                return None, problem
            spec = {"kind": str(ClaimKind.ABSENCE), "text": text, "round": rnd["n"], "phase": rnd.get("phase")}
            plan["prepared"] = pr.prepare_claim(reg, corpus, spec)
            record = None
        needles = ac.get("needles") or []
        names = ac.get("name_words") or ([ac["name_word"]] if ac.get("name_word") else [])
        if not all(isinstance(x, str) for x in list(needles) + list(names)):
            return None, f"{lid}: needles and name words are strings"
        if record is None:
            record = pr.run_absence(reg, corpus, text, list(needles), list(names))
            plan["record"] = record
    except (Usage, Refused, SpanError) as exc:
        return None, f"{lid}: {type(exc).__name__}: {exc}"
    dispositions, problem = _hit_dispositions(corpus, record, ac.get("hits"))
    if problem:
        return None, f"{lid}: {problem}"
    merged = dict(record.get("dispositions") or {}, **dispositions)
    result = absence_result(dict(record, dispositions=merged))
    if result == AbsenceResult.SUPPORTED_HIT:
        return None, f"{lid}: a hit SUPPORTS the proposition, so the corpus does discuss it; the lead is not at the boundary (chase it)"
    if result == AbsenceResult.NOT_GRADABLE:
        return None, f"{lid}: the absence is not gradable (testability {record.get('testability')}); rephrase the proposition"
    if result not in (AbsenceResult.ABSENT, AbsenceResult.HITS_DISPOSED):
        left = [h for h in record.get("hits") or [] if h["key"] not in merged]
        return None, (f"{lid}: {len(left)} absence hit(s) undisposed: " + "; ".join(
            f"{h['key']} {h['sid'][:8]} {h['text'][:80]!r}" for h in left[:8])
            + "; dispose every hit (NOT-THE-PROPOSITION, BOILERPLATE, SAME-SOURCE-RESTATEMENT, OTHER + note) or do not call it a boundary")
    plan["dispositions"] = dispositions
    return plan, None


def _write_absence(reg: Registry, corpus: Corpus, plan: dict, by: str) -> str:
    """Write the validated BOUNDARY path: the claim (new or existing), its record, the hit dispositions, the ABSENT
    grade. Returns the claim id."""
    cid = plan.get("cid") or reg.add_claim(plan["prepared"], by=by)["id"]
    if plan.get("record") is not None:
        reg.set_absence(cid, plan["record"], by=by)
    for key, d in plan["dispositions"].items():
        reg.dispose_hit(cid, key, HitDisposition(d["disposition"]), d.get("note"), by=by)
    if reg.claims[cid].get("grade") != Grade.ABSENT:
        reg.grade_claim(cid, Grade.ABSENT, by=by)
    return cid


def _disposition_plan(reg: Registry, corpus: Corpus, e: dict, rnd: dict) -> Tuple[Optional[_Plan], Optional[str]]:
    """A disposition entry's content validated pure, the lead itself aside: the disposition dict, the searches, the
    absence lint on its reason and cap, and the BOUNDARY path. Shared by the DISPOSE worker (`_entry_plan` adds the shape
    and the lock rule) and the REMEDIATE worker's re-dispose and lead-successor paths (plan 0006 C2)."""
    lid = e["lead"]
    d, problem = _disposition_of(e, rnd["n"])
    if problem:
        return None, problem
    searched = e.get("searched") or []
    if not isinstance(searched, list) or not all(isinstance(s, str) for s in searched):
        return None, f"{lid}: searched is a list of logged search ids (S<n>)"
    try:
        records = reg.search_records(searched)
    except Usage as exc:
        return None, f"{lid}: {exc}"
    absence = None
    if d["kind"] == LeadDisposition.BOUNDARY:
        absence, problem = _absence_plan(reg, corpus, e, rnd)
        if problem:
            return None, problem
    for field in ("reason", "cap"):           # the store checks the reason; a worker's cap is held to the same rule
        problem = lint.absence_note_problem(d.get(field), records, absence is not None)
        if problem:
            return None, f"{lid}: {field}: {problem}"
    return _Plan(lid, d, searched, absence), None


def _entry_plan(reg: Registry, corpus: Corpus, m: dict, rnd: dict, e: object, in_scope: List[str], seen: set
                ) -> Tuple[Optional[_Plan], Optional[str]]:
    """One entry validated pure: the shape, the disposition dict, the searches, the lock rule (a worker never
    unlocks), the absence lint on its reason and cap, and the BOUNDARY path."""
    problem = _entry_shape_problem(e, in_scope, seen)
    if problem:
        return None, problem
    plan, problem = _disposition_plan(reg, corpus, e, rnd)
    if problem:
        return None, problem
    ld = reg.get_active_lead(e["lead"])
    problem = reg.dispose_lock_problem(ld, plan.disposition)
    if problem:
        return None, problem
    return plan, None


def _write_disposition(reg: Registry, corpus: Corpus, p: _Plan, by: str, claims_added: List[str]) -> dict:
    """Write one validated disposition plan: the BOUNDARY absence claim first (a new one joins `claims_added`), then
    `dispose_lead` with `by`. Returns the lead."""
    d = dict(p.disposition)
    if p.absence is not None:
        cid = _write_absence(reg, corpus, p.absence, by)
        d["claim"] = cid
        if not p.absence.get("cid"):
            claims_added.append(cid)
    return reg.dispose_lead(p.lid, d, unlock=False, searched=p.searched or None, by=by)


def _apply_dispose(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict,
                   applied: Dict[str, object], rejected: List[dict]) -> str:
    """The DISPOSE worker's one section (plan 0006 B3): every entry validated pure first (`_entry_plan`), then each
    valid entry written through `dispose_lead` (and, for BOUNDARY, the absence claim path) with `by`; an entry the
    store still refuses is rejected with its message. APPLIED when every lead of the job is disposed, REFUSED when
    none is, else PARTIAL; `undisposed` names the leads a rebuild covers."""
    job = m.get("job") or {}
    rnd = reg.flow["rounds"].get(str(job.get("round"))) or {"n": job.get("round"), "phase": m.get("phase")}
    in_scope = list(job.get("leads") or [])
    entries = out.get("dispositions")
    if not isinstance(entries, list):
        return _refuse(rejected, "dispositions must be a list of {lead, kind, ...} entries", SECTION_DISPOSE)
    seen: set = set()
    plans: List[_Plan] = []
    for i, e in enumerate(entries, 1):
        plan, problem = _entry_plan(reg, corpus, m, rnd, e, in_scope, seen)
        lid = e.get("lead") if isinstance(e, dict) else None
        if problem:
            rejected.append({"section": SECTION_DISPOSE, "entry": i, "lead": lid, "problem": problem})
            continue
        seen.add(lid)
        plans.append(plan)
    disposed: Dict[str, str] = {}
    claims_added: List[str] = []
    for p in plans:
        try:
            ld = _write_disposition(reg, corpus, p, _by(jid), claims_added)
            disposed[p.lid] = str(ld["disposition"]["kind"])
        except (Usage, Refused, TypeError, ValueError, KeyError) as exc:
            rejected.append({"section": SECTION_DISPOSE, "lead": p.lid, "problem": f"{type(exc).__name__}: {exc}",
                             "claims_added": list(claims_added)})
    undisposed = [lid for lid in in_scope if lid not in disposed]
    applied[SECTION_DISPOSE] = {"round": job.get("round"), "disposed": disposed, "claims_added": claims_added,
                                "undisposed": undisposed, "entries": len(entries),
                                "rejected": sum(1 for r in rejected if r.get("section") == SECTION_DISPOSE)}
    if not disposed:
        return fs.JOB_REFUSED
    return fs.JOB_APPLIED if not undisposed and not applied[SECTION_DISPOSE]["rejected"] else fs.JOB_PARTIAL


# --------------------------------------------------------------------------- the REMEDIATE worker (plan 0006 C2)


# What each action's entry may carry beside `item`, `action` and `defects`; anything else is rejected by name.
ACTION_KEYS: Dict[str, frozenset] = {
    "retire-successor": frozenset({"reason", "successor"}), "regrade": frozenset({"grade", "note"}),
    "split": frozenset({"reason", "parts", "grades"}), "retire": frozenset({"reason", "note"}),
    "re-eval": frozenset({"eval", "thin_spots", "misreadings"}), "re-dispose": frozenset({"disposition"}),
    "contest": frozenset({"why"}),
}
# What a successor or split-part spec may not carry (the ASK row's forbidden fields, less `premises`: a FAILED
# INFERENCE's successor names its premises; plus `successor_of`, which the recorder sets to the item).
SUCCESSOR_FORBIDDEN = dict({k: v for k, v in ROW_FORBIDDEN.items() if k not in ("premises", "ask", "round", "phase")},
                           successor_of="the recorder sets the predecessor to the item being remediated",
                           ask="the origin is inherited from the item", round="the origin is inherited from the item",
                           phase="the origin is inherited from the item")
LEAD_SUCCESSOR_KEYS = frozenset({"text", "disposition"})


class _Fix:
    """One validated REMEDIATE entry, ready to write: the item, its kind, the action, the defects the worker listed
    and the prepared pieces the write needs."""

    def __init__(self, iid: str, kind: str, action: str, defects: List[str], **data: object):
        self.iid, self.kind, self.action, self.defects, self.data = iid, kind, action, defects, data


def _defects(e: dict) -> Tuple[Optional[List[str]], Optional[str]]:
    """The entry's `defects`: an optional list of non-empty strings under the cap."""
    raw = e.get("defects")
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, f"{e.get('item')}: defects is a list of one-line defect descriptions"
    out: List[str] = []
    for i, d in enumerate(raw, 1):
        text, problem = _text(d, f"{e.get('item')}: defects[{i}]")
        if problem:
            return None, problem
        out.append(text)
    return out, None


def _fix_shape_problem(e: object, in_scope: List[str], seen: set, reg: Registry) -> Optional[str]:
    """Why a REMEDIATE entry is not the shape the brief asked for: an object naming a scoped item once, one of the seven
    actions, the action fit to the item's kind, and only that action's fields."""
    if not isinstance(e, dict):
        return "a remediate entry must be an object with item, action and the action's fields"
    iid = e.get("item")
    if iid not in in_scope:
        return f"item {iid!r} is not an item of this job ({in_scope})"
    if iid in seen:
        return f"{iid} appears in two entries; one fix per item"
    action = e.get("action")
    if action not in REMEDIATE_ACTIONS:
        return f"{iid}: action {action!r} is not one of {sorted(REMEDIATE_ACTIONS)}"
    kind, _ = reg.find_item(iid)
    if kind not in REMEDIATE_ACTIONS[action]:
        return f"{iid}: {action} applies to {' or '.join(REMEDIATE_ACTIONS[action])}, not to a {kind}"
    extra = sorted(set(e) - {"item", "action", "defects"} - ACTION_KEYS[action])
    if extra:
        return f"{iid}: {extra} are not fields of {action} ({sorted(ACTION_KEYS[action])})"
    return None


def _successor_spec(reg: Registry, corpus: Corpus, c: dict, spec: object, what: str
                    ) -> Tuple[Optional[Tuple[dict, Grade, Optional[str]]], Optional[str]]:
    """A successor or split-part spec validated pure: only row fields (`SUCCESSOR_FORBIDDEN` by name), a grade under
    the store's kind rules (never PENDING, never ABSENCE: an ABSENCE claim is remediated through its lead's BOUNDARY
    path), laid over the item's origin as `claim split` lays a part (`merge_spec` with the inherited fields), the
    lineage set to the item, prepared through `prepare_claim` with the lint. ((prepared, grade, note), None) or
    (None, why)."""
    if not isinstance(spec, dict):
        return None, f"{what} must be an object with kind, sid, find, text and grade"
    extra = sorted(k for k in spec if k in SUCCESSOR_FORBIDDEN)
    if extra:
        return None, f"{what}: " + "; ".join(f"`{k}`: {SUCCESSOR_FORBIDDEN[k]}" for k in extra)
    unknown = sorted(set(spec) - ROW_KEYS - {"premises"})
    if unknown:
        return None, f"{what}: {unknown} are not claim spec fields"
    if not isinstance(spec.get("grade"), str):
        return None, f"{what}: a successor carries its grade (you grade every claim you propose)"
    origin = c.get("origin") or {}
    inherited = {"ask": origin.get("ask"), "phase": origin.get("phase"), "round": c.get("round"),
                 "sid": c.get("attributed_sid"), "sentences": origin.get("sentences"), "kind": c.get("kind")}
    over = {k: v for k, v in spec.items() if k not in ("grade", "note")}
    merged = cl.merge_spec({}, over, {k: v for k, v in inherited.items() if v is not None})
    merged["successor_of"] = c["id"]
    note = spec.get("note")
    if note is not None:
        _, problem = _text(note, f"{what}: note")
        problem = problem or lint.absence_note_problem(note, [], False)
        if problem:
            return None, problem
        merged["notes"] = [note]
    try:
        kind = parse_enum(ClaimKind, str(merged.get("kind", "")), "kind")
        grade = parse_enum(Grade, str(spec["grade"]), "grade")
    except Usage as exc:
        return None, f"{what}: {exc}"
    if kind == ClaimKind.ABSENCE:
        return None, f"{what}: an ABSENCE claim is remediated through its lead's BOUNDARY path (a DISPOSE job), not by a successor"
    if grade == Grade.PENDING:
        return None, f"{what}: PENDING is not a grade a worker gives; grade the span (or UNTESTABLE)"
    problem = Registry.grade_kind_problem(kind, grade)
    if problem:
        return None, f"{what}: {problem}"
    try:
        prepared = pr.prepare_claim(reg, corpus, merged)
    except (Usage, Refused, SpanError) as exc:
        return None, worker_lint_text(f"{what}: {type(exc).__name__}: {exc}")
    return (prepared, grade, note), None


def _reason(e: dict, iid: str, required: bool = True) -> Tuple[Optional[str], Optional[str]]:
    """The entry's `reason` under the cap (required unless said otherwise)."""
    if e.get("reason") is None and not required:
        return None, None
    return _text(e.get("reason"), f"{iid}: reason")


def _claim_fix(reg: Registry, corpus: Corpus, c: dict, e: dict, action: str, defects: List[str]
               ) -> Tuple[Optional[_Fix], Optional[str]]:
    """A claim's fix validated pure: regrade (a real change under the kind rules), retire (a reason), retire-successor
    (a reason and one prepared successor), split (two or more prepared parts with their grades)."""
    iid = c["id"]
    if action == "regrade":
        try:
            grade = parse_enum(Grade, str(e.get("grade")), "grade")
        except Usage as exc:
            return None, f"{iid}: {exc}"
        if grade == Grade.PENDING:
            return None, f"{iid}: PENDING is not a grade a worker gives"
        problem = Registry.grade_kind_problem(ClaimKind(c["kind"]), grade)
        if problem:
            return None, f"{iid}: {problem}"
        if str(grade) == c.get("grade"):
            return None, (f"{iid}: a regrade to {grade}, the grade it already carries, changes nothing (the next "
                          "`--remediate` would refuse it as unchanged); contest it or propose another action")
        note = e.get("note")
        if note is not None:
            _, problem = _text(note, f"{iid}: note")
            problem = problem or lint.absence_note_problem(note, [], bool(c.get("absence")))
            if problem:
                return None, problem
        return _Fix(iid, "claim", action, defects, grade=grade, note=note), None
    reason, problem = _reason(e, iid, required=action != "split")
    if problem:
        return None, problem
    if action == "retire":
        note = e.get("note")
        if note is not None:
            _, problem = _text(note, f"{iid}: note")
            if problem:
                return None, problem
        return _Fix(iid, "claim", action, defects, reason=reason, note=note), None
    if action == "retire-successor":
        got, problem = _successor_spec(reg, corpus, c, e.get("successor"), f"{iid}: successor")
        if problem:
            return None, problem
        return _Fix(iid, "claim", action, defects, reason=reason, successor=got), None
    parts, grades = e.get("parts"), e.get("grades")
    if not isinstance(parts, list) or len(parts) < 2:
        return None, f"{iid}: a split needs at least two part specs in `parts`"
    if not isinstance(grades, list) or len(grades) != len(parts):
        return None, f"{iid}: `grades` lists one grade per part ({len(parts)} parts)"
    prepared = []
    for i, (part, grade) in enumerate(zip(parts, grades), 1):
        if not isinstance(part, dict):
            return None, f"{iid}: parts[{i}] must be an object"
        got, problem = _successor_spec(reg, corpus, c, dict(part, grade=grade), f"{iid}: parts[{i}]")
        if problem:
            return None, problem
        prepared.append(got)
    return _Fix(iid, "claim", action, defects, reason=reason, parts=prepared), None


def _lead_fix(reg: Registry, corpus: Corpus, ld: dict, e: dict, action: str, defects: List[str]
              ) -> Tuple[Optional[_Fix], Optional[str]]:
    """A lead's fix validated pure: re-dispose (one DISPOSE entry over the lead's own round), retire (a reason),
    retire-successor (a successor lead's text with an optional disposition for it)."""
    lid = ld["id"]
    rnd = reg.flow["rounds"].get(str(ld.get("round"))) or {"n": ld.get("round"), "phase": None}
    if action == "re-dispose":
        d = e.get("disposition")
        if not isinstance(d, dict):
            return None, f"{lid}: `disposition` is an object in the DISPOSE worker's form ({{kind, ...}})"
        entry = dict(d, lead=lid)
        problem = _entry_shape_problem(entry, [lid], set())
        if problem:
            return None, problem
        plan, problem = _disposition_plan(reg, corpus, entry, rnd)
        if problem:
            return None, problem
        problem = reg.dispose_lock_problem(ld, plan.disposition)
        if problem:
            return None, problem
        return _Fix(lid, "lead", action, defects, plan=plan), None
    reason, problem = _reason(e, lid)
    if problem:
        return None, problem
    if action == "retire":
        return _Fix(lid, "lead", action, defects, reason=reason, note=e.get("note")), None
    succ = e.get("successor")
    if not isinstance(succ, dict) or set(succ) - LEAD_SUCCESSOR_KEYS:
        return None, f"{lid}: a lead's successor is {{text, disposition?}}"
    text, problem = _text(succ.get("text"), f"{lid}: successor.text")
    if problem:
        return None, problem
    plan = None
    if succ.get("disposition") is not None:
        d = succ["disposition"]
        if not isinstance(d, dict):
            return None, f"{lid}: successor.disposition is an object in the DISPOSE worker's form"
        entry = dict(d, lead=f"{lid}'s successor")
        extra = sorted(set(entry) - ENTRY_KEYS)
        if extra:
            return None, f"{lid}: successor.disposition carries {extra}, not disposition fields"
        plan, problem = _disposition_plan(reg, corpus, entry, rnd)
        if problem:
            return None, problem
    return _Fix(lid, "lead", action, defects, reason=reason, text=text, plan=plan), None


def _fix_plan(reg: Registry, corpus: Corpus, m: dict, e: object, in_scope: List[str], seen: set,
              rejected: List[dict]) -> Tuple[Optional[_Fix], Optional[str]]:
    """One REMEDIATE entry validated pure: the shape, the item's status and lock (a worker never unlocks; only
    `contest` applies to a locked item), the defects list, then the action's own checks. `contest` needs the item
    unchanged since its FAIL and no defect listed (a contest with a defect contradicts itself)."""
    problem = _fix_shape_problem(e, in_scope, seen, reg)
    if problem:
        return None, problem
    iid, action = e["item"], e["action"]
    kind, item = reg.find_item(iid)
    defects, problem = _defects(e)
    if problem:
        return None, problem
    if item.get("status") != STATUS_ACTIVE:
        return None, f"{iid} is {item.get('status')}; retired items are immutable (their successors are `--remediate`'s)"
    if action == "contest":
        why, problem = _text(e.get("why"), f"{iid}: why")
        if problem:
            return None, problem
        if defects:
            return None, f"{iid}: a contest lists no defect; {len(defects)} listed. Fix the item or drop the defects"
        failed_hash = ((m.get("job") or {}).get("failed") or {}).get(iid)
        if failed_hash and item["hash"] != failed_hash:
            return None, f"{iid} changed since its FAIL ({failed_hash[:12]} -> {item['hash'][:12]}); `--remediate` judges it, nothing to contest"
        return _Fix(iid, kind, action, defects, why=why, hash=item["hash"]), None
    if is_locked(item):
        return None, f"{iid} is locked (a witness PASSed exactly this content); a worker never unlocks it"
    if kind == "claim":
        return _claim_fix(reg, corpus, item, e, action, defects)
    if kind == "lead":
        return _lead_fix(reg, corpus, item, e, action, defects)
    plan, problem = _eval_plan(reg, corpus, item, e, rejected, SECTION_REMEDIATE)
    if problem:
        return None, problem
    return _Fix(iid, "ask", action, defects, eval=plan), None


def _write_fix(reg: Registry, corpus: Corpus, fix: _Fix, by: str, claims_added: List[str], leads_added: List[str]
               ) -> dict:
    """Write one validated fix through the registry's own verbs with `by`; returns what was applied for the job."""
    d = fix.data
    if fix.action == "regrade":
        reg.grade_claim(fix.iid, d["grade"], d.get("note"), by=by)
        return {"action": fix.action, "grade": str(d["grade"])}
    if fix.action == "retire":
        if fix.kind == "claim":
            reg.retire_claim(fix.iid, d["reason"], d.get("note"), by=by)
        else:
            reg.retire_lead(fix.iid, d["reason"], note=d.get("note"), by=by)
        return {"action": fix.action, "reason": d["reason"]}
    if fix.action == "retire-successor" and fix.kind == "claim":
        prepared, grade, note = d["successor"]
        new = reg.add_claim(prepared, by=by)["id"]
        claims_added.append(new)
        reg.grade_claim(new, grade, note, by=by)
        reg.retire_claim(fix.iid, d["reason"], None, [new], by=by)
        return {"action": fix.action, "successor": new, "grade": str(grade), "reason": d["reason"]}
    if fix.action == "retire-successor":
        ld = reg.get_active_lead(fix.iid)
        new = reg.add_lead(d["text"], ld.get("round"), successor_of=fix.iid, by=by)["id"]
        leads_added.append(new)
        disposition = None
        if d.get("plan") is not None:
            p = d["plan"]
            disposition = str(_write_disposition(reg, corpus, _Plan(new, p.disposition, p.searched, p.absence), by,
                                                 claims_added)["disposition"]["kind"])
        reg.retire_lead(fix.iid, d["reason"], successor=new, by=by)
        return {"action": fix.action, "successor": new, "disposition": disposition, "reason": d["reason"]}
    if fix.action == "split":
        ids: List[str] = []
        for prepared, grade, note in d["parts"]:
            new = reg.add_claim(prepared, by=by)["id"]
            claims_added.append(new)
            ids.append(new)
            reg.grade_claim(new, grade, note, by=by)
        reg.retire_claim(fix.iid, "SPLIT", d.get("reason"), ids, by=by)
        return {"action": fix.action, "successors": ids, "reason": d.get("reason")}
    if fix.action == "re-eval":
        a = reg.get_ask(fix.iid)
        got = _write_eval(reg, a, d["eval"], by, None, leads_added)
        return dict(got, action=fix.action)
    ld = _write_disposition(reg, corpus, d["plan"], by, claims_added)        # re-dispose
    return {"action": fix.action, "disposition": str(ld["disposition"]["kind"])}


def _apply_remediate(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict,
                     applied: Dict[str, object], rejected: List[dict]) -> str:
    """The REMEDIATE worker's one section (plan 0006 C2): every entry validated pure first (`_fix_plan`: the shape, the
    item's status and lock, the defects, the action's own checks through `prepare_claim`, the kind rules, the eval
    plan, the disposition plan), then each valid fix written through the registry's own verbs with `by`; `contest`
    writes nothing and is recorded with the item's hash so the next build prints `--remediate --contest`. An entry the
    store still refuses is rejected with its message and the claims or leads already added named. APPLIED when every
    scoped item is fixed or contested and nothing was rejected, REFUSED when nothing was, else PARTIAL; `unaddressed`
    names the items a rebuild covers."""
    job = m.get("job") or {}
    in_scope = list(job.get("items") or [])
    entries = out.get("items")
    if not isinstance(entries, list):
        return _refuse(rejected, "items must be a list of {item, action, ...} entries", SECTION_REMEDIATE)
    seen: set = set()
    fixes: List[_Fix] = []
    before = len(rejected)
    for i, e in enumerate(entries, 1):
        fix, problem = _fix_plan(reg, corpus, m, e, in_scope, seen, rejected)
        iid = e.get("item") if isinstance(e, dict) else None
        if problem:
            rejected.append({"section": SECTION_REMEDIATE, "entry": i, "item": iid, "problem": problem})
            continue
        seen.add(iid)
        fixes.append(fix)
    items: Dict[str, dict] = {}
    contested: Dict[str, dict] = {}
    defects: Dict[str, List[str]] = {}
    claims_added: List[str] = []
    leads_added: List[str] = []
    for fix in fixes:
        if fix.defects:
            defects[fix.iid] = fix.defects
        if fix.action == "contest":
            contested[fix.iid] = {"why": fix.data["why"], "hash": fix.data["hash"]}
            continue
        try:
            items[fix.iid] = _write_fix(reg, corpus, fix, _by(jid), claims_added, leads_added)
        except (Usage, Refused, TypeError, ValueError, KeyError) as exc:
            rejected.append({"section": SECTION_REMEDIATE, "item": fix.iid, "action": fix.action,
                             "problem": f"{type(exc).__name__}: {exc}", "claims_added": list(claims_added),
                             "leads_added": list(leads_added)})
    unaddressed = [iid for iid in in_scope if iid not in items and iid not in contested]
    n_rejected = len(rejected) - before
    applied[SECTION_REMEDIATE] = {"items": items, "contested": contested, "defects": defects, "claims_added": claims_added,
                                  "leads_added": leads_added, "unaddressed": unaddressed, "entries": len(entries),
                                  "rejected": n_rejected}
    if not items and not contested:
        return fs.JOB_REFUSED
    return fs.JOB_APPLIED if not unaddressed and not n_rejected else fs.JOB_PARTIAL


# --------------------------------------------------------------------------- the COVER worker (plan 0006 H3)


def _cover_entry_problem(reg: Registry, m: dict, e: object, in_scope: List[str], seen: set) -> Optional[str]:
    """One COVER entry validated pure: the shape, the label (a thread of this job, once), the status and the backing
    it needs, against the job's own scope: COVERED names active non-ABSENCE claims the manifest scoped, BOUNDARY a
    scoped lead `_boundary_backing` accepts, OPEN no backing and a one-line `why`."""
    if not isinstance(e, dict):
        return "an entry must be an object {label, status, claims | lead, why}"
    extra = sorted(set(e) - COVER_KEYS)
    if extra:
        return f"{e.get('label')!r}: {extra} are not thread entry fields"
    label = e.get("label")
    if label not in in_scope:
        return f"{label!r} is not a thread of this job"
    if label in seen:
        return f"{label!r} appears in two entries"
    try:
        status = ThreadStatus.parse(str(e.get("status") or ""), "status")
    except ValueError as exc:
        return f"{label!r}: {exc}"
    claims, lead = e.get("claims"), e.get("lead")
    if e.get("why") is not None or status == ThreadStatus.OPEN:
        _, problem = _text(e.get("why"), f"{label!r}: why")
        if problem:
            return problem
    if status == ThreadStatus.OPEN:
        return f"{label!r}: an OPEN thread carries no backing; drop `claims` / `lead`" if claims or lead else None
    scope = m.get("scope") or {}
    if status == ThreadStatus.COVERED:
        if lead or not isinstance(claims, list) or not claims or not all(isinstance(c, str) for c in claims):
            return f"{label!r}: COVERED names `claims` (a list of the claim ids shown) and no `lead`"
        for cid in claims:
            c = reg.claims.get(cid)
            if cid not in (scope.get("claims") or {}) or c is None:
                return f"{label!r}: {cid} is not a claim of this job"
            if c.get("status") != STATUS_ACTIVE:
                return f"{label!r}: {cid} is {c.get('status')}; COVERED rests on active claims only"
            if c.get("kind") == ClaimKind.ABSENCE:
                return (f"{label!r}: {cid} is an ABSENCE claim; an absence bounds a thread (BOUNDARY with its lead), it "
                        "never covers one")
        return None
    if claims or not isinstance(lead, str) or lead not in (scope.get("leads") or {}):
        return f"{label!r}: BOUNDARY names one `lead` of this job (a BOUNDARY-disposed lead shown) and no `claims`"
    try:
        tt._boundary_backing(reg, None, lead)
    except (Refused, Usage) as exc:
        return f"{label!r}: {exc}"
    return None


def _apply_cover(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict,
                 applied: Dict[str, object], rejected: List[dict]) -> str:
    """The COVER worker's one section (plan 0006 H3): every entry validated pure first (`_cover_entry_problem`), then
    the COVERED and BOUNDARY entries written as ONE territory version through `evidence_territory.propose_many` with
    `by`; OPEN entries write nothing and are recorded with their `why`. `unbacked` names every thread of the job left
    without backing (OPEN, rejected, or given no entry), which row 16 chases at this evidence. REFUSED when nothing was
    backed and nothing left OPEN with a why, APPLIED when every thread got a status, else PARTIAL."""
    job = m.get("job") or {}
    phase = job.get("phase")
    in_scope = list(job.get("threads") or [])
    t = fs.territory(reg.flow, phase)
    if t is None or t["sha"] != (job.get("territory") or {}).get("sha"):
        return _refuse(rejected, f"the territory of {phase} moved since the build; a new COVER job judges the new "
                                 "version", SECTION_COVER)
    entries = out.get("threads")
    if not isinstance(entries, list):
        return _refuse(rejected, "threads must be a list of {label, status, ...} entries", SECTION_COVER)
    seen: set = set()
    proposals: List[dict] = []
    left_open: Dict[str, str] = {}
    why_not: Dict[str, str] = {}
    for i, e in enumerate(entries, 1):
        key = tt.resolve_label(in_scope, e.get("label")) if isinstance(e, dict) else None
        if key is not None:                      # I-4: the stored key from here on, never the worker's echo of it
            e = dict(e, label=key)
        problem = _cover_entry_problem(reg, m, e, in_scope, seen)
        label = e.get("label") if isinstance(e, dict) else None
        if problem:
            rejected.append({"section": SECTION_COVER, "entry": i, "thread": label, "problem": problem})
            if isinstance(label, str) and label in in_scope and label not in seen:
                why_not.setdefault(label, f"rejected: {problem}")
            continue
        seen.add(label)
        status = ThreadStatus.parse(str(e["status"]), "status")
        if status == ThreadStatus.OPEN:
            left_open[label] = e["why"]
        else:
            proposals.append({"label": label, "status": str(status), "claims": e.get("claims"), "lead": e.get("lead")})
    version, backed = None, {}
    if proposals:
        try:
            version, backed, refusals = tt.propose_many(reg, corpus, phase, proposals, _by(jid))
        except (Refused, Usage) as exc:
            refusals = [{"label": p["label"], "problem": str(exc)} for p in proposals]
        for r in refusals:
            rejected.append({"section": SECTION_COVER, "thread": r["label"], "problem": r["problem"]})
            why_not.setdefault(r["label"], f"rejected: {r['problem']}")
    unbacked = {label: left_open.get(label) or why_not.get(label) or "the job gave no entry for it"
                for label in in_scope if label not in backed}
    n_rejected = sum(1 for r in rejected if r.get("section") == SECTION_COVER)
    applied[SECTION_COVER] = {"phase": phase, "version": version["version"] if version else None, "backed": backed,
                              "left_open": left_open, "unbacked": unbacked, "claims_stamp": job.get("claims_stamp"),
                              "territory_sha": version["sha"] if version else t["sha"], "entries": len(entries),
                              "rejected": n_rejected, "rules": fs.COVER_RULES}
    if not backed and not left_open:
        return fs.JOB_REFUSED
    every = all(label in backed or label in left_open for label in in_scope)
    return fs.JOB_APPLIED if every and not n_rejected else fs.JOB_PARTIAL


# --------------------------------------------------------------------------- the job


def _binding_problem(m: dict, out: dict) -> Optional[str]:
    """Whether the output names the item its manifest holds: the ask of an ASK job, the round of a DISPOSE job, the
    phase and territory sha of a COVER job. A REMEDIATE output is bound by its manifest alone (sha, nonce, role:
    `evidence_verdict._binding_problem`)."""
    job = m.get("job") or {}
    if m["role"] in (Role.REMEDIATE, Role.FINDINGS):      # bound by the manifest alone (sha, nonce, role)
        return None
    if m["role"] == Role.COVER:
        if str(out.get("phase")) != str(job.get("phase")):
            return f"the output names phase {out.get('phase')!r}; manifest {m['sha'][:12]} holds phase {job.get('phase')}"
        sha = str((job.get("territory") or {}).get("sha"))
        if str(out.get("territory_sha")) != sha:
            return (f"the output names territory {str(out.get('territory_sha'))[:12]!r}; manifest {m['sha'][:12]} holds "
                    f"territory {sha[:12]}")
        return None
    if m["role"] == Role.DISPOSE:
        if str(out.get("round")) != str(job.get("round")):
            return f"the output names round {out.get('round')!r}; manifest {m['sha'][:12]} holds round {job.get('round')}"
        return None
    if str(out.get("ask")) != str(job.get("ask")):
        return f"the output names ask {out.get('ask')!r}; manifest {m['sha'][:12]} holds {job.get('ask')}"
    return None


def _apply(reg: Registry, corpus: Corpus, m: dict, jid: str, out: dict, applied: Dict[str, object],
           rejected: List[dict]) -> Dict[str, str]:
    """Every section of the worker's output applied by role: {section: its result}."""
    results: Dict[str, str] = {}
    if m["role"] == Role.DISPOSE:
        results[SECTION_DISPOSE] = _apply_dispose(reg, corpus, m, jid, out, applied, rejected)
        return results
    if m["role"] == Role.REMEDIATE:
        results[SECTION_REMEDIATE] = _apply_remediate(reg, corpus, m, jid, out, applied, rejected)
        return results
    if m["role"] == Role.COVER:
        results[SECTION_COVER] = _apply_cover(reg, corpus, m, jid, out, applied, rejected)
        return results
    if m["role"] == Role.FINDINGS:
        results[fs.SECTION_FINDINGS] = _apply_findings(reg, m, jid, out, applied, rejected)
        return results
    for section in fs.sections_of(m):
        fn = _apply_eval_section if section == SECTION_EVAL else _apply_claims_section
        got = fn(reg, corpus, m, jid, out, applied, rejected)
        if got is not None:                   # an empty CLAIMS section did nothing and takes no part in the result
            results[section] = got
    return results


def ingest_job(reg: Registry, corpus: Corpus, run: WitnessRun, rec: dict, m: dict, refused: Optional[str],
               proof: dict, refusal_class: Optional[str], deaths: List[str]) -> dict:
    """One proven worker stop in (`evidence_verdict._header`'s results); the job record written and the output applied
    in the same transition. The manifest record is marked INGESTED first, so this shard's scoped items leave
    `fs.outstanding` before the store verbs run; the store's outstanding guard still refuses a write under any other
    outstanding manifest except this job's own sibling shards (`set_ask_eval(except_build=)`)."""
    job = m.get("job") or {}
    jid = fs.next_id(reg.flow, "J")
    free = bool(refused) and not _repeat_refusal(reg, m)
    rec["status"], rec["job"] = fs.INGESTED, jid
    applied: Dict[str, object] = {}
    rejected: List[dict] = []
    results: Dict[str, str] = {}
    if not refused:
        out = run.verdict
        problem = _binding_problem(m, out)
        if problem:
            rejected.append({"section": "all", "problem": problem})
        elif out.get("recheck_not_clean") is True:
            rejected.append({"section": "all", "problem": "the worker reported its recheck not CLEAN and applied nothing"})
        else:
            results = _apply(reg, corpus, m, jid, out, applied, rejected)
    result = fs.JOB_REFUSED if refused else _result(results, applied)
    usage = dict(run.usage or {})
    subagent_tokens = usage.pop("subagent_tokens", None)
    j = {
        "id": jid, "kind": "job", "agent": run.agent_id, "session": run.session, "manifest": m["sha"], "role": m["role"],
        "notebook": m.get("notebook"), "phase": m.get("phase"), "round": m.get("round"), "item": fs.job_item(m),
        "section": job.get("section"), "shard": m.get("shard"), "at": now(), "started": run.started,
        "transcript_sha256": run.transcript_sha256, "prompt_sha256": run.prompt_sha256,
        "registry_head": m.get("registry_head"), "proof_of_read": proof, "refused": refused,
        "refused_class": refusal_class, "model_observed": run.model_observed, "models_observed": run.models_observed,
        "spawn_model": run.spawn_model, "usage": usage, "subagent_tokens": subagent_tokens,
        "stop_class": tr.STOP_PROCEDURAL if refused else tr.STOP_VERDICT, "siblings_died": deaths,
        "free_refusal": free, "result": result, "applied": applied, "rejected": rejected,
    }
    if run.reread_of:
        # plan 0006 K (G7 E3): one run, two reads; the refused record stays as the record of its refusal, superseded, and
        # its tokens move to the new job so the alarm tally and `report` count the run once
        prior = reg.flow["jobs"][run.reread_of]
        j["reread_of"] = run.reread_of
        prior["superseded_by"] = jid
        prior["subagent_tokens_moved_to"] = jid
        prior["subagent_tokens"] = 0
        prior["usage"] = {}
    reg.flow.setdefault("jobs", {})[jid] = j
    ws.record_job_anchor(reg.data["notebook"], j)      # before the save, as a verdict is (plan 0006 C, tracker 0018 a-13)
    # The alarm check runs after every ingest; `evidence_alarm.tally` counts jobs too (plan 0006 C3), so a worker-only
    # phase raises its BUDGET_ALARM like a witnessed one.
    detail = alarm.check(reg)
    if detail:
        es.raise_escalation(reg, EscalationKind.BUDGET_ALARM, **detail)
    reg.flow_event("job-ingest", job=jid, agent=run.agent_id, manifest=m["sha"], role=m["role"], result=result,
                   refused=refused, item=fs.job_item(m), rejected=len(rejected), reread_of=run.reread_of)
    return j


# --------------------------------------------------------------------------- what the recorder and the CLI print


def _claims_summary(cl_: dict) -> str:
    committed = cl_.get("committed") or []
    line = f"claims {len(committed)} imported"
    if committed:
        line += f" ({', '.join(committed)})"
    if cl_.get("rejected"):
        line += f", {cl_['rejected']} row(s) rejected"
    if cl_.get("pruned"):
        line += f", {len(cl_['pruned'])} pruned"
    if cl_.get("unaddressed"):
        line += f", {len(cl_['unaddressed'])} spec(s) unaddressed"
    return line


def _dispose_summary(d: dict) -> str:
    disposed = d.get("disposed") or {}
    line = f"round {d.get('round')}: {len(disposed)} lead(s) disposed"
    if disposed:
        line += " (" + ", ".join(f"{lid} {kind}" for lid, kind in disposed.items()) + ")"
    if d.get("claims_added"):
        line += f", absence claims {d['claims_added']}"
    if d.get("undisposed"):
        line += f", undisposed {d['undisposed']}"
    return line


def _remediate_summary(rm: dict) -> str:
    items = rm.get("items") or {}
    line = f"{len(items)} item(s) remediated"
    if items:
        line += " (" + ", ".join(f"{iid} {d.get('action')}" + (f" -> {d.get('successor') or d.get('successors')}"
                                                              if d.get("successor") or d.get("successors") else "")
                                 for iid, d in items.items()) + ")"
    if rm.get("contested"):
        line += f", contested {sorted(rm['contested'], key=fs.id_order)}"
    if rm.get("unaddressed"):
        line += f", unaddressed {rm['unaddressed']}"
    return line


def _finding_entry_problem(reg: Registry, scope_claims: Dict[str, str], e: object, seen_texts: set) -> Optional[str]:
    """One FINDINGS entry validated pure (plan 0006 K, K-10): the shape, a kind of `FindingKind`, non-empty text no
    active finding already carries, supports and againsts that are active claims this manifest scoped (never an id the
    worker was not handed), at least one support, no claim on both sides."""
    if not isinstance(e, dict):
        return "a finding must be an object {text, kind, supports, against, load_bearing, cap}"
    extra = sorted(set(e) - FINDING_KEYS)
    if extra:
        return f"{extra} are not finding fields"
    text, problem = _text(e.get("text"), "text")
    if problem:
        return problem
    key = " ".join(text.lower().split())
    for fid, f in reg.findings.items():
        if f.get("status") == STATUS_ACTIVE and " ".join(str(f.get("text") or "").lower().split()) == key:
            return f"duplicate of {fid} (an active finding with this text)"
    if key in seen_texts:
        return "duplicate of an earlier entry of this job"
    try:
        parse_enum(FindingKind, str(e.get("kind") or ""), "kind")
    except Usage as exc:
        return str(exc)
    for field in ("supports", "against"):
        ids = e.get(field) if e.get(field) is not None else []
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            return f"{field} must be a list of claim ids"
        unknown = [x for x in ids if x not in scope_claims]
        if unknown:
            return f"{field} {unknown} are not claims this job was handed (the scoped claims are listed in the brief)"
    if not e.get("supports"):
        return "a finding rests on at least one claim in `supports`"
    if set(e.get("supports") or []) & set(e.get("against") or []):
        return "a claim cannot both support and oppose one finding"
    if e.get("cap") is not None and not isinstance(e.get("cap"), str):
        return "cap is a string or null"
    return None


def _apply_findings(reg: Registry, m: dict, jid: str, out: dict, applied: Dict[str, object], rejected: List[dict]) -> str:
    """The FINDINGS worker's one section (plan 0006 K, K-10): every entry validated pure, then added through
    `Registry.add_finding(by="worker J<n>")`; a rejected entry is listed with the tool's message. APPLIED when every entry
    added, PARTIAL when some, REFUSED when none (an empty list included: the research's findings are what the deliverable
    rests on, so "nothing to add" is a refusal the streak bounds, with `none_because` kept on the job)."""
    entries = out.get("findings")
    if not isinstance(entries, list):
        return _refuse(rejected, "findings must be a list of {text, kind, supports, against, load_bearing, cap} entries",
                       fs.SECTION_FINDINGS)
    scope_claims = (m.get("scope") or {}).get("claims") or {}
    added: List[str] = []
    seen: set = set()
    for i, e in enumerate(entries, 1):
        problem = _finding_entry_problem(reg, scope_claims, e, seen)
        if problem is None:
            try:
                f = reg.add_finding(str(e["text"]), parse_enum(FindingKind, str(e.get("kind")), "kind"),
                                    list(e.get("supports") or []), list(e.get("against") or []),
                                    bool(e.get("load_bearing")), e.get("cap"), by=_by(jid))
            except (Usage, Refused) as exc:
                problem = f"{type(exc).__name__}: {exc}"
            else:
                added.append(f["id"])
                seen.add(" ".join(str(e["text"]).lower().split()))
                continue
        rejected.append({"section": fs.SECTION_FINDINGS, "entry": i, "problem": problem})
    n_rejected = sum(1 for r in rejected if r.get("section") == fs.SECTION_FINDINGS)
    applied[fs.SECTION_FINDINGS] = {"added": added, "rejected": n_rejected, "entries": len(entries),
                                    "claims_stamp": (m.get("job") or {}).get("claims_stamp"),
                                    "none_because": out.get("none_because")}
    if not added:
        return fs.JOB_REFUSED
    return fs.JOB_APPLIED if not n_rejected else fs.JOB_PARTIAL


def _findings_summary(d: dict) -> str:
    added = d.get("added") or []
    line = f"findings {len(added)} added" + (f" ({', '.join(added)})" if added else "")
    if d.get("rejected"):
        line += f", {d['rejected']} rejected"
    if not added and d.get("none_because"):
        line += f"; the worker added none: {str(d['none_because'])[:160]}"
    return line


def _cover_summary(c: dict) -> str:
    """`backed 18 (COVERED 16, BOUNDARY 2), left OPEN 7, rejected 0` (plan 0006 H3), with the version it committed."""
    backed = c.get("backed") or {}
    kinds = Counter(backed.values())
    line = (f"backed {len(backed)} (COVERED {kinds.get(str(ThreadStatus.COVERED), 0)}, BOUNDARY "
            f"{kinds.get(str(ThreadStatus.BOUNDARY), 0)}), left OPEN {len(c.get('left_open') or {})}, rejected "
            f"{c.get('rejected', 0)}")
    if c.get("version"):
        line += f"; territory {c.get('phase')} v{c['version']}"
    return line


def _next(j: dict, nb: str, root: Optional[Path]) -> str:
    """What to run next after this job: `flow next`'s command, read from the registry at `root` (plan 0006 D1; tracker
    0019 b-5 retired the hand-written hints), or `flow next` itself when the caller has no registry root."""
    import evidence_next as nx  # noqa: PLC0415 -- evidence_next imports the flow stack; this module is below it
    if root is None:
        return f"`{nx.EV} flow next --notebook {nb}`"
    return nx.next_line(root, nb)


def job_line(j: dict, nb: str, root: Optional[Path] = None) -> str:
    """The one line for an ingested job (plan 0006 A5, B): what was applied, what was rejected, the cost, the refusal,
    and what to run next (`flow next`'s command when `root` names the registry directory)."""
    line = f"{j['id']} {j['role']} {j['result']} from worker {str(j.get('agent'))[:8]} (manifest {str(j.get('manifest'))[:12]})"
    parts: List[str] = []
    ev = (j.get("applied") or {}).get(SECTION_EVAL)
    if ev:
        parts.append(f"eval on {ev['ask']}, leads +{len(ev['leads_added'])}" + (f" ({', '.join(ev['leads_added'])})"
                     if ev["leads_added"] else "") + f", misreadings {ev['misreadings']}"
                     + (f" ({ev['misreadings_dropped']} dropped: no locating segment)" if ev.get("misreadings_dropped") else ""))
    cl_ = (j.get("applied") or {}).get(SECTION_CLAIMS)
    if cl_:
        parts.append(_claims_summary(cl_))
    d = (j.get("applied") or {}).get(SECTION_DISPOSE)
    if d:
        parts.append(_dispose_summary(d))
    rm = (j.get("applied") or {}).get(SECTION_REMEDIATE)
    if rm:
        parts.append(_remediate_summary(rm))
    cv = (j.get("applied") or {}).get(SECTION_COVER)
    if cv:
        parts.append(_cover_summary(cv))
    fd = (j.get("applied") or {}).get(fs.SECTION_FINDINGS)
    if fd:
        parts.append(_findings_summary(fd))
    if parts:
        line += ": " + "; ".join(parts)
    if j.get("rejected"):
        first = j["rejected"][0]
        line += f"; rejected {len(j['rejected'])}: {first.get('section')}: {str(first.get('problem'))[:160]}"
    if j.get("subagent_tokens") is not None:
        line += f"; {j['subagent_tokens']:,} subagent tokens"
    if j.get("model_observed"):
        line += f"; model {j['model_observed']}"
    if j.get("refused"):
        line += (f". Recorded as REFUSED ({j.get('stop_class') or 'PROCEDURAL'}) because {j['refused']}; it applied "
                 "nothing")
    return line + f". Next: {_next(j, nb, root)}"
