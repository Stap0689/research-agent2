#!/usr/bin/env python3
"""evidence_territory.py -- territory convergence and the cycle record (plan 0002 Phase D3 / D4).

A phase's territory is the map of threads its exit witnesses judge. The witnesses of the first exit build
(their manifests carry no territory stamp) MAP: the first ingested verdict freezes version 1 from its map,
every later shard of that build merges its locating threads into it; every thread needs a substance span
the tool re-locates (`relocate_segments`), the rest are dropped and logged. A mapping build never closes
the phase, and every thread a witness supplies freezes OPEN whatever status it suggests (T-0002-f-11,
user decision 2026-10-28): the actor backs each one, COVERED with the claims that cover it or BOUNDARY with a
BOUNDARY-disposed lead and its absence claim, before `phase exit-request` builds a judging exit. Later exit
witnesses JUDGE the frozen threads against that backing (PASS / FAIL with re-locating evidence) and may
propose additions, which must locate and are recorded as proposals; `territory propose` turns accepted
proposals (or one actor-named thread with a span) into the next version. A FAIL on a frozen BOUNDARY thread
with locating evidence is a BOUNDARY_DISPUTE escalation that pauses the phase; a resolution pins the thread
for that version or reopens it in the next.

`cycle_record` renders what the user sees on EXIT_STALL: every exit attempt of the phase with its result
and defect classes, and whether the evidence-set gate still holds.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import evidence_flow as fl
import evidence_flow_state as fs
from evidence_corpus import Corpus
from evidence_flow_state import Outcome, Role, ThreadStatus
from evidence_io import Refused, Usage, canonical_hash, delimited, now, printable
from evidence_prepare import relocate_segments
from evidence_schema import STATUS_ACTIVE, STATUS_RETIRED, ClaimKind, LeadDisposition, is_locked, parse_enum
from evidence_store import Registry

LEGACY_LABEL_CUT = 120      # the cut `thread_label` made before plan 0006 J; stored keys from then may be this long
FailProblem = Callable[[dict], Optional[str]]      # evidence_verdict's FAIL validator (reason, note, evidence)


def thread_label(value: object) -> Optional[str]:
    """A thread label: a non-empty single-line string of printable characters, whole. Never cut (plan 0006 J): the
    120-character cut was the root of G6 I-4 (a label cut on a space matched nothing a worker echoed)."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return printable(text) if text else None


def _label_key(label: str) -> str:
    """The form two labels are compared in: printable, whitespace collapsed, and `>>>` as the brief shows it (`> > >`,
    the delimiter defuse of `evidence_io.delimited`), so a worker's echo of a shown label maps back (plan 0006 J, A-12)."""
    return " ".join(printable(label).replace(">>>", "> > >").split())


def resolve_label(keys: Iterable[str], raw: object) -> Optional[str]:
    """The stored thread key a witness's, a worker's or the actor's label names, or None (plan 0006 I-4): an exact
    match first, else the one key equal to it with whitespace collapsed and no edge spaces. A label stored before
    `thread_label` stripped its cut can end in a space, and an echo of it never does; stored keys are never rewritten,
    since `threads_sha` binds them into EXIT manifests. None when no key, or more than one, matches."""
    if not isinstance(raw, str):
        return None
    keys = list(keys)
    if raw in keys:
        return raw
    lab = thread_label(raw)
    if lab is None:
        return None
    if lab in keys:
        return lab
    hits = [k for k in keys if _label_key(k) == _label_key(lab)]
    if not hits:         # a key stored under the old 120-character cut, named by its whole label (plan 0006 J)
        hits = [k for k in keys if len(k) == LEGACY_LABEL_CUT and _label_key(lab).startswith(_label_key(k))]
    return hits[0] if len(hits) == 1 else None


def threads_sha(threads: Dict[str, dict]) -> str:
    """The hash bound into EXIT manifests: labels, substance, status and backing (pins are metadata). A thread
    without backing hashes as it did before backing existed, so a legacy territory keeps its sha."""
    return canonical_hash({label: dict({"substance": t["substance"], "status": t["status"]},
                                       **({"backing": t["backing"]} if t.get("backing") else {}))
                           for label, t in sorted(threads.items())})


def _thread_from(corpus: Corpus, raw: object) -> Tuple[Optional[dict], Optional[str]]:
    """(thread, problem) from a witness's or the actor's `{label, substance[, status]}`: it is built OPEN, and a
    status the witness suggested is kept as `suggested` (a witness-set COVERED or BOUNDARY has no backing a judge
    could check; the actor's status and backing are applied by `_propose_named`)."""
    if not isinstance(raw, dict):
        return None, "a thread must be an object"
    label = thread_label(raw.get("label"))
    if not label:
        return None, "a thread needs a label"
    n, problem = relocate_segments(corpus, raw.get("substance"))
    if problem or n == 0:
        return None, f"{label}: substance {problem or 'is missing; every thread needs a locating span'}"
    try:
        status = ThreadStatus.parse(str(raw.get("status") or ThreadStatus.OPEN), "status")
    except ValueError as exc:
        return None, f"{label}: {exc}"
    th = {"label": label, "substance": raw["substance"], "status": str(ThreadStatus.OPEN), "pinned_by": None,
          "backing": None}
    if status != ThreadStatus.OPEN:
        th["suggested"] = str(status)
    return th, None


def _backing(reg: Registry, status: ThreadStatus, claims: Optional[List[str]], lead: Optional[str]) -> Optional[dict]:
    """The backing a status needs (T-0002-f-11): COVERED names active claims, BOUNDARY a BOUNDARY-disposed lead
    whose absence claim is active, OPEN names neither. Refused or Usage otherwise."""
    if status == ThreadStatus.OPEN:
        if claims or lead:
            raise Usage("an OPEN thread carries no backing; drop --claims / --lead")
        return None
    if status == ThreadStatus.COVERED:
        return _covered_backing(reg, claims, lead)
    return _boundary_backing(reg, claims, lead)


def _covered_backing(reg: Registry, claims: Optional[List[str]], lead: Optional[str]) -> dict:
    if lead or not claims:
        raise Usage("COVERED needs --claims C1,C2 (the active claims that cover the thread) and no --lead")
    for cid in claims:
        c = reg.claims.get(cid)
        if c is None or c.get("status") != STATUS_ACTIVE:
            raise Refused(f"{cid} is not an active claim; COVERED rests on active claims only")
        if c.get("kind") == ClaimKind.ABSENCE:      # plan 0006 H3: an absence bounds a thread, it never covers one
            raise Refused(f"{cid} is an ABSENCE claim; COVERED rests on claims that carry the thread, and an absence "
                          "backs BOUNDARY through its BOUNDARY-disposed lead")
    return {"claims": sorted(set(claims), key=fs.id_order)}


def _boundary_backing(reg: Registry, claims: Optional[List[str]], lead: Optional[str]) -> dict:
    if claims or not lead:
        raise Usage("BOUNDARY needs --lead L (a BOUNDARY-disposed lead) and no --claims")
    ld = reg.leads.get(lead)
    disp = (ld or {}).get("disposition") or {}
    if disp.get("kind") != LeadDisposition.BOUNDARY:
        raise Refused(f"{lead} is not a BOUNDARY-disposed lead; dispose it BOUNDARY with its absence claim first")
    c = reg.claims.get(disp.get("claim"))
    if c is None or c.get("status") != STATUS_ACTIVE or c.get("kind") != ClaimKind.ABSENCE:
        raise Refused(f"{lead}'s absence claim {disp.get('claim')} is not an active ABSENCE claim")
    return {"lead": lead, "claim": disp["claim"]}


def stale_backing(reg: Registry, t: Optional[dict]) -> List[str]:
    """Backed threads whose backing no longer holds: a claim retired, or a lead re-disposed since it was set (even
    to BOUNDARY over another absence claim: the backing re-derived today must equal the one recorded)."""
    out = []
    for label, th in (t["threads"] if t else {}).items():
        b = th.get("backing")
        if not b:
            continue
        try:
            now_b = _backing(reg, ThreadStatus.parse(th["status"], "status"), b.get("claims"), b.get("lead"))
        except (Refused, Usage, ValueError):
            now_b = None
        if now_b != b:
            out.append(label)
    return sorted(out)


def _commit_version(reg: Registry, phase: str, threads: Dict[str, dict], by: str, note: str,
                    proposals: Optional[Dict[str, dict]] = None) -> dict:
    prev = fs.territory(reg.flow, phase)
    version = {"version": (prev["version"] + 1) if prev else 1, "threads": threads, "sha": threads_sha(threads),
               "frozen_at": now(), "by": by, "note": note,
               "proposals": proposals if proposals is not None else fs.proposals(prev)}
    reg.flow.setdefault("territory", {})[phase] = version
    return version


def _map_threads(corpus: Corpus, w_territory: object, known: Dict[str, dict]) -> Tuple[Dict[str, dict], List[dict]]:
    """A mapping witness's threads and proposed additions as (locating threads by label, dropped with problems);
    labels already in `known` are dropped as duplicates."""
    raw = w_territory if isinstance(w_territory, dict) else {}
    candidates = list(raw.get("threads") or []) + list(raw.get("proposed_additions") or [])
    threads: Dict[str, dict] = {}
    dropped: List[dict] = []
    for item in candidates:
        t, problem = _thread_from(corpus, item)
        if t is None:
            dropped.append({"thread": item if isinstance(item, dict) else None, "problem": problem})
        elif t["label"] in threads or t["label"] in known:
            dropped.append({"thread": item, "problem": f"{t['label']}: duplicate label", "located": True})
        else:
            threads[t["label"]] = t
    return threads, dropped


def map_exit(reg: Registry, corpus: Corpus, phase: str, w_territory: object, vid: str) -> Tuple[int, List[dict]]:
    """Exit #1, any shard of the mapping build: the first map that locates a thread freezes version 1, every
    later shard's locating threads merge into it (same version, sha recomputed); nothing a mapping witness says
    is graded. Returns (threads this map located, counting a label another shard already froze; the dropped
    threads). A map that locates nothing writes nothing, so the next exit build maps again (T-0002-d-Q1)."""
    t = fs.territory(reg.flow, phase)
    new, dropped = _map_threads(corpus, w_territory, t["threads"] if t else {})
    located = len(new) + sum(1 for d in dropped if d.get("located"))
    if not located:
        return 0, dropped
    if t is None:
        _commit_version(reg, phase, new, vid, "frozen at exit verdict #1", proposals={})
    else:
        t["threads"].update(new)
        t["sha"] = threads_sha(t["threads"])
        t.setdefault("merged", []).append({"verdict": vid, "added": sorted(new), "at": now()})
    return located, dropped


def _basis(reg: Registry, th: dict) -> Optional[str]:
    """What a PASS on a thread rests on, as one hash: its substance, status, backing, the hash of every backing item
    and the corpus. None when it has no backing or a backing item is gone or retired. Any change to these is new work to judge."""
    ids = fs.thread_backing(th)
    items = {iid: reg.find_item(iid)[1] for iid in ids}
    if not ids or any(i is None or i.get("status") == STATUS_RETIRED for i in items.values()):
        return None
    return canonical_hash({"substance": th["substance"], "status": th["status"], "backing": th["backing"],
                           "corpus": reg.corpus_pin.get("stable_content_sha"),
                           "items": {iid: i["hash"] for iid, i in items.items()}})


def thread_bases(reg: Registry, phase: str) -> Dict[str, Optional[str]]:
    """{label: basis} of the frozen threads, bound into an EXIT manifest: what its witness is shown."""
    t = fs.territory(reg.flow, phase)
    return {label: _basis(reg, th) for label, th in sorted((t["threads"] if t else {}).items())}


def stamp_passes(reg: Registry, t: Optional[dict], outcomes: Dict[str, dict], shown: Dict[str, Optional[str]]) -> None:
    """Record on each PASS the basis it was given on, so the next exit can tell an unchanged thread from new work. A
    thread whose basis moved since the build (`shown`, the manifest's) gets none: the witness judged something else."""
    for label, o in outcomes.items():
        th = (t["threads"] if t else {}).get(label)
        if o.get("outcome") == "PASS" and th:
            now_basis = _basis(reg, th)
            o["basis"] = now_basis if now_basis == shown.get(label) else None


def closed_threads(reg: Registry, phase: str) -> Dict[str, str]:
    """{label: verdict id} of the frozen threads an earlier exit witness PASSed and nothing has changed since (closed
    passes, user decision 2026-12-26). The next exit judges only what is left: before this, one failed thread sent every
    passed one back to a fresh witness, which could fail them on detail lost between agents. A thread is closed while its
    basis is the one it passed on and all its backing is locked. A later FAIL or a `phase reopen` clears the pass, and a
    FAIL from any witness of an exit outweighs a PASS from another witness of the same exit, in either order."""
    t = fs.territory(reg.flow, phase)
    if t is None:
        return {}
    since = max((str(r.get("at") or "") for r in fs.phase_reopens(fs.phase_record(reg.flow, phase))
                 if r["kind"] == fs.REOPEN_ACTOR), default="")
    passed: Dict[str, Tuple[str, Optional[str]]] = {}
    failed = set()                       # (build, label): the threads some witness of that exit build FAILed
    for vid, v in fs.verdicts_in_order(reg.flow):
        if v.get("role") != fs.Role.EXIT or v.get("phase") != phase or v.get("refused") or str(v.get("at")) <= since:
            continue
        build = ((reg.flow["manifests"].get(str(v.get("manifest"))) or {}).get("manifest") or {}).get("build")
        for label, o in (v.get("threads") or {}).items():
            if o.get("outcome") == "PASS" and (build, label) not in failed:
                passed[label] = (str(o.get("carried") or vid), o.get("basis"))
            elif o.get("outcome") == "FAIL":
                failed.add((build, label))
                passed.pop(label, None)
    return {label: vid for label, (vid, basis) in sorted(passed.items())
            if basis and label in t["threads"] and basis == _basis(reg, t["threads"][label])
            and all(is_locked(reg.find_item(i)[1]) for i in fs.thread_backing(t["threads"][label]))}


def _judge_frozen(corpus: Corpus, frozen: Dict[str, dict], raw_threads: object, fail_problem: FailProblem,
                  closed: Dict[str, str]) -> Tuple[Dict[str, dict], List[dict]]:
    """A judging witness's thread entries against the frozen threads: ({label: outcome}, logged)."""
    outcomes: Dict[str, dict] = {}
    logged: List[dict] = []
    for entry in raw_threads or []:
        raw = entry.get("label") if isinstance(entry, dict) else None
        label = resolve_label(frozen, raw) or thread_label(raw)
        if not label or label in outcomes:
            logged.append({"thread": label, "outcome": "INVALID", "problem": "thread entry without a label, or repeated"})
            continue
        if label not in frozen:
            logged.append({"thread": label, "outcome": "OUT-OF-SCOPE", "problem": "not a frozen thread; propose it"})
            continue
        if label in closed:
            if entry.get("verdict") != "PASS":
                logged.append({"thread": label, "outcome": "CLOSED", "verdict": entry.get("verdict"),
                               "reason": entry.get("reason"), "note": entry.get("note"),
                               "evidence": entry.get("evidence"),
                               "problem": f"passed by {closed[label]} and unchanged since; the pass stands"})
            continue
        outcomes[label] = _judge_one(frozen[label], entry, fail_problem)
    outcomes.update({label: {"verdict": "PASS", "outcome": "PASS", "carried": vid} for label, vid in closed.items()
                     if label in frozen})
    for label in frozen:
        outcomes.setdefault(label, {"outcome": "UNJUDGED"})
    return outcomes, logged


def _judge_one(thread: dict, entry: dict, fail_problem: FailProblem) -> dict:
    verdict = entry.get("verdict")
    base = {"verdict": verdict, "reason": entry.get("reason"), "note": entry.get("note")}
    if verdict == "PASS":
        return dict(base, outcome="PASS")
    if verdict != "FAIL":
        return dict(base, outcome="INVALID", problem="verdict must be PASS or FAIL")
    problem = fail_problem(entry)
    if problem:
        return dict(base, outcome="INVALID", problem=problem)
    if thread.get("pinned_by"):
        return dict(base, outcome="PINNED", pinned_by=thread["pinned_by"])
    return dict(base, outcome="FAIL", evidence=entry.get("evidence"), dispute=thread["status"] == ThreadStatus.BOUNDARY)


def _collect_proposals(corpus: Corpus, frozen: Dict[str, dict], raw_additions: object) -> Tuple[List[dict], List[dict]]:
    """A judging witness's proposed additions: (locating proposals, dropped)."""
    proposals: List[dict] = []
    logged: List[dict] = []
    for item in raw_additions or []:
        th, problem = _thread_from(corpus, item)
        if th is None:
            logged.append({"thread": (item or {}).get("label") if isinstance(item, dict) else None,
                           "outcome": "DROPPED", "problem": problem})
        elif resolve_label(frozen, th["label"]) is not None:
            logged.append({"thread": th["label"], "outcome": "DROPPED", "problem": "already a frozen thread"})
        else:
            proposals.append(th)
    return proposals, logged


def judge_threads(reg: Registry, corpus: Corpus, phase: str, w_territory: object, fail_problem: FailProblem,
                  closed: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, dict], List[dict], List[dict]]:
    """A later exit witness against the frozen territory: ({label: outcome}, logged entries, locating
    proposals). An outcome is PASS, FAIL (valid evidence; BOUNDARY threads become disputes), PINNED (a FAIL on
    a thread the user pinned), INVALID or UNJUDGED. `closed` threads (the manifest's) keep their earlier
    PASS. `fail_problem(entry)` is evidence_verdict's validator."""
    t = fs.territory(reg.flow, phase)
    frozen = t["threads"] if t else {}
    raw = w_territory if isinstance(w_territory, dict) else {}
    outcomes, logged = _judge_frozen(corpus, frozen, raw.get("threads"), fail_problem, closed or {})
    proposals, more = _collect_proposals(corpus, frozen, raw.get("proposed_additions"))
    return outcomes, logged + more, proposals


def record_proposals(reg: Registry, phase: str, proposals: List[dict], vid: str) -> None:
    """Keep a judging witness's locating proposals on the territory until `territory propose` versions them."""
    t = fs.territory(reg.flow, phase)
    if t is None:
        return
    store = t.setdefault("proposals", {})
    for th in proposals:
        store[th["label"]] = dict(th, by=vid, at=now())


def _accept_proposals(corpus: Corpus, t: dict, threads: Dict[str, dict], from_verdict: str
                      ) -> Tuple[List[str], Dict[str, dict]]:
    """Accept every locating proposal a verdict recorded: (labels added, the proposals left)."""
    pending = {k: v for k, v in fs.proposals(t).items() if v.get("by") == from_verdict}
    if not pending:
        raise Refused(f"{from_verdict} recorded no locating proposal for this phase")
    for k, v in pending.items():
        n, problem = relocate_segments(corpus, v.get("substance"))
        if problem or n == 0:
            raise Refused(f"proposal {k} no longer locates ({problem}); it cannot enter the territory")
        threads[k] = {"label": k, "substance": v["substance"], "status": str(ThreadStatus.OPEN), "pinned_by": None,
                      "backing": None}
    return sorted(pending), {k: v for k, v in fs.proposals(t).items() if k not in pending}


def _propose_named(reg: Registry, corpus: Corpus, t: dict, threads: Dict[str, dict], label: Optional[str],
                   substance: Optional[list], status: Optional[str], claims: Optional[List[str]],
                   lead: Optional[str]) -> Tuple[List[str], Dict[str, dict]]:
    """One actor thread with its span, or a status change of a frozen thread, with the backing its status
    needs: (labels added, proposals left)."""
    lab = resolve_label(threads, label) or thread_label(label)
    if not lab:
        raise Usage("territory propose needs --from-verdict V, or --label with --sid/--find or --status")
    st_enum = parse_enum(ThreadStatus, status, "status") if status else None
    if substance:
        th, problem = _thread_from(corpus, {"label": lab, "substance": substance})
        if th is None:
            raise Refused(problem or "the thread does not locate")
    elif lab in threads and st_enum:
        th = dict(threads[lab])
    else:
        raise Usage(f"{lab}: a new thread needs --sid and --find; a frozen thread's status change needs --status")
    st_enum = st_enum or ThreadStatus.OPEN
    backing = _backing(reg, st_enum, claims, lead)
    failed = th.get("failed_backing")
    if failed and backing and {k: backing.get(k) for k in ("claims", "lead", "claim")} == \
            {k: failed.get(k) for k in ("claims", "lead", "claim")}:
        raise Refused(f"{lab}: exit witness {failed.get('verdict')} FAILed exactly this backing ({failed.get('reason')}: "
                      f"{str(failed.get('note') or '')[:200]}); back it with what that witness said is missing, or leave it OPEN")
    th.update(status=str(st_enum), backing=backing)
    if failed and backing:
        th.setdefault("backing_history", []).append(failed)
        th.pop("failed_backing", None)
    if st_enum != ThreadStatus.OPEN:
        th.pop("suggested", None)
    threads[lab] = th
    return [lab], {k: v for k, v in fs.proposals(t).items() if k != lab}


def propose(reg: Registry, corpus: Corpus, phase: str, *, from_verdict: Optional[str] = None,
            label: Optional[str] = None, substance: Optional[list] = None, status: Optional[str] = None,
            claims: Optional[List[str]] = None, lead: Optional[str] = None, note: str = "") -> dict:
    """The next territory version: the locating proposals a verdict recorded (`from_verdict`, each OPEN), or
    one actor-named thread with its span (`label`, `substance`, `status`), or a status change of a frozen
    thread (`label`, `status`, no substance). COVERED needs `claims`, BOUNDARY a BOUNDARY `lead`. Refused before
    version 1 exists. The actor's verb (fail-open, R6): its `territory-propose` event carries no `by`, so `report`
    counts it as an actor-typed judgment (plan 0006 H3)."""
    t = _proposable(reg, phase)
    threads = {k: dict(v, pinned_by=None) for k, v in t["threads"].items()}
    if from_verdict:
        if claims or lead:
            raise Usage("--from-verdict adds OPEN threads; back each one with a later --label --status call")
        added, left = _accept_proposals(corpus, t, threads, from_verdict)
    else:
        added, left = _propose_named(reg, corpus, t, threads, label, substance, status, claims, lead)
    version = _commit_version(reg, phase, threads, "actor", note or f"propose {added}", proposals=left)
    reg.flow_event("territory-propose", phase=phase, version=version["version"], sha=version["sha"], added=added)
    return version


def _proposable(reg: Registry, phase: str) -> dict:
    """The phase's frozen territory, refused on a closed phase (plan 0005 A7: it changes only after `phase reopen`),
    before version 1, and while an exit manifest of the phase is outstanding (its witnesses judge it as built)."""
    if fs.phase_closed(reg.flow, phase):
        fl._require_phase_open(reg, phase)
    t = fs.territory(reg.flow, phase)
    if t is None:
        raise Refused(f"phase {phase} has no frozen territory yet; the first exit verdict freezes version 1")
    busy = sorted(sha[:12] for sha, rec in fs.outstanding(reg.flow).items()
                  if rec["manifest"].get("role") == Role.EXIT and rec["manifest"].get("phase") == phase)
    if busy:
        raise Refused(f"exit manifest(s) {busy} of phase {phase} are outstanding; their witnesses judge the territory "
                      "as built. Ingest them first")
    return t


def propose_many(reg: Registry, corpus: Corpus, phase: str, entries: List[dict], by: str
                 ) -> Tuple[Optional[dict], Dict[str, str], List[dict]]:
    """Plan 0006 H3: the COVER worker's backings as ONE territory version. Each entry `{label, status, claims, lead}`
    is a status change of a frozen thread through `_propose_named` (the same backing rules as the actor's verb); an
    entry the rules refuse is rejected with the tool's message and the rest still apply. One `_commit_version` and
    one `territory-propose` event carrying `by`, or none when nothing applied. Returns (the version or None,
    {label: status applied}, [{label, problem}])."""
    t = _proposable(reg, phase)
    threads = {k: dict(v, pinned_by=None) for k, v in t["threads"].items()}
    left = dict(fs.proposals(t))
    applied: Dict[str, str] = {}
    rejected: List[dict] = []
    for e in entries:
        label = resolve_label(threads, e.get("label")) or e.get("label")
        if label not in threads:
            rejected.append({"label": label, "problem": f"{label!r} is not a frozen thread of phase {phase}"})
            continue
        try:
            _propose_named(reg, corpus, t, threads, label, None, e.get("status"), e.get("claims"), e.get("lead"))
        except (Refused, Usage, ValueError) as exc:
            rejected.append({"label": label, "problem": str(exc)})
            continue
        left.pop(label, None)
        applied[label] = str(threads[label]["status"])
    if not applied:
        return None, applied, rejected
    added = sorted(applied)
    version = _commit_version(reg, phase, threads, by, f"{by}: backed {added}", proposals=left)
    reg.flow_event("territory-propose", phase=phase, version=version["version"], sha=version["sha"], added=added, by=by)
    return version, applied, rejected


def fail_backing(reg: Registry, phase: str, outcomes: Dict[str, dict], vid: str) -> List[str]:
    """Plan 0006 K (G7 pause 5, K-8): a judging exit's FAIL on a COVERED thread (a BOUNDARY FAIL is a dispute card)
    changes the territory: the thread goes back to OPEN with no backing, and the backing the witness failed is kept on it
    as `failed_backing` {claims | lead + claim, verdict, reason, note, at}. So `phase exit-request` refuses until the
    thread is re-backed, `flow next` row 16 offers it to COVER with the FAIL shown, and the recorder refuses re-backing it
    with the identical set (`_propose_named`). Before this, V19's FAIL on "single-database execution match" left the
    territory untouched and V21 re-judged the same backing PASS. One new version, one event; returns the labels reopened."""
    t = fs.territory(reg.flow, phase)
    if t is None:
        return []
    threads = {k: dict(v) for k, v in t["threads"].items()}
    reopened: List[str] = []
    for label, o in outcomes.items():
        th = threads.get(label)
        if th is None or o.get("outcome") != "FAIL" or o.get("dispute") or not th.get("backing"):
            continue
        th["failed_backing"] = dict(th["backing"], verdict=vid, reason=o.get("reason"), note=o.get("note"), at=now(),
                                    status=th["status"])
        th["status"], th["backing"] = str(ThreadStatus.OPEN), None
        th.pop("pinned_by", None)
        reopened.append(label)
    if not reopened:
        return []
    version = _commit_version(reg, phase, threads, f"verdict {vid}", f"exit witness {vid} FAILed the backing of {sorted(reopened)}",
                              proposals=fs.proposals(t))
    reg.flow_event("territory-fail-backing", phase=phase, version=version["version"], sha=version["sha"],
                   threads=sorted(reopened), verdict=vid)
    return sorted(reopened)


def pin_thread(reg: Registry, phase: str, label: str, eid: str) -> None:
    """keep-boundary: the thread stays as it is for this version; a later dispute on it is logged, not escalated."""
    t = fs.territory(reg.flow, phase)
    key = resolve_label(t["threads"], label) if t else None
    if key is not None:
        t["threads"][key]["pinned_by"] = eid


def reopen_thread(reg: Registry, phase: str, label: str, eid: str) -> dict:
    """reopen-thread: a new version with the thread back to OPEN (it must be chased)."""
    t = fs.territory(reg.flow, phase)
    key = resolve_label(t["threads"], label) if t else None
    if key is None:
        raise Refused(f"{label} is not a frozen thread of phase {phase}")
    threads = {k: dict(v, pinned_by=None) for k, v in t["threads"].items()}
    threads[key].update(status=str(ThreadStatus.OPEN), backing=None)
    return _commit_version(reg, phase, threads, eid, f"reopened {label} by {eid}")


def show(reg: Registry, phase: str) -> dict:
    """`territory show`: the frozen territory, the exit-FAIL streak and the phase record."""
    return {"phase": phase, "territory": fs.territory(reg.flow, phase), "exit_fails": fs.exit_fails(reg.flow, phase),
            "phase_record": fs.phase_record(reg.flow, phase)}


# --------------------------------------------------------------------------- the cycle record


def _new_attempt(build: Optional[str]) -> dict:
    return {"build": build, "verdicts": [], "results": [], "fail_reasons": Counter(), "failed_items": [],
            "threads_failed": [], "proposals": [], "refused": []}


def _exit_attempts(reg: Registry, phase: str) -> List[dict]:
    """Every exit attempt of a phase (one per manifest build, chronological) with its verdicts, result, the
    FAIL reasons by item and thread, the locating proposals and any refusal."""
    builds: Dict[Optional[str], dict] = {}
    for vid, v in fs.verdicts_in_order(reg.flow):
        if v.get("role") != Role.EXIT or v.get("phase") != phase:
            continue
        build = reg.flow["manifests"][v["manifest"]]["manifest"].get("build")
        if build not in builds:
            builds[build] = _new_attempt(build)
        b = builds[build]
        b["verdicts"].append(vid)
        b["results"].append(v["result"])
        for iid, o in v["outcomes"].items():
            if o["outcome"] not in (Outcome.LOCKED, Outcome.PASS_RECORDED):
                b["fail_reasons"][o.get("reason") or o["outcome"]] += 1
                b["failed_items"].append(iid)
        for label, o in (v.get("threads") or {}).items():
            if o.get("outcome") not in ("PASS", "PINNED"):
                b["threads_failed"].append(label)
                b["fail_reasons"]["thread:" + str(o.get("reason") or o.get("outcome"))] += 1
        b["proposals"] += list(v.get("proposals") or [])
        if v.get("refused"):
            b["refused"].append(v["refused"])
    return [dict(b, fail_reasons=dict(b["fail_reasons"]), result="FAIL" if "FAIL" in b["results"] else "PASS")
            for b in builds.values()]


def _phase_item_counts(reg: Registry, phase: str) -> Tuple[int, int]:
    """(active items of the phase, how many are locked)."""
    return fl.member_counts(reg, fl.phase_members(reg, phase))


def cycle_record(reg: Registry, phase: str) -> dict:
    """What the user decides on at EXIT_STALL: the exit attempts, the exit-FAIL streak, the locked share of the
    phase's items, the territory's open threads and proposals, open escalations, the remediation set."""
    active, locked = _phase_item_counts(reg, phase)
    t = fs.territory(reg.flow, phase)
    return {"phase": phase, "attempts": _exit_attempts(reg, phase), "exit_fails": fs.exit_fails(reg.flow, phase),
            "items": {"active": active, "locked": locked},
            "territory": {"version": t["version"] if t else None, "open_threads": fs.threads_to_chase(t),
                          "proposals": sorted(fs.proposals(t))},
            "escalations": [{"id": e["id"], "kind": e["kind"], "item": e.get("item"), "thread": e.get("thread")}
                            for e in reg.open_escalations()],
            "remediation": sorted(fs.failed(reg.flow), key=fs.id_order), "phase_record": fs.phase_record(reg.flow, phase)}


def render_cycle_record(rec: dict) -> str:
    """The cycle record as the text the actor pastes before asking the user."""
    lines = [f"CYCLE RECORD phase {rec['phase']}: {len(rec['attempts'])} exit attempt(s), consecutive exit FAILs "
             f"{rec['exit_fails']}, items locked {rec['items']['locked']}/{rec['items']['active']}"]
    for i, a in enumerate(rec["attempts"], 1):
        lines.append(f"  #{i} build {a['build']} {a['result']} verdicts {a['verdicts']}; fail reasons {a['fail_reasons'] or 'none'}"
                     f"; items {a['failed_items'] or 'none'}; threads failed "
                     f"{[delimited(x, 120) for x in a['threads_failed']] or 'none'}; "
                     f"locating proposals {len(a['proposals'])}"
                     + (f"; refused: {[delimited(x, 200) for x in a['refused']]}" if a["refused"] else ""))
    t = rec["territory"]
    lines.append(f"  territory v{t['version']}: open threads {[delimited(x, 120) for x in t['open_threads']] or 'none'}; "
                 f"proposals {[delimited(x, 120) for x in t['proposals']] or 'none'}")
    lines.append(f"  open escalations {rec['escalations'] or 'none'}; remediation {rec['remediation'] or 'none'}; "
                 f"phase {rec['phase_record'].get('status')}")
    lines.append("  Options: continue (another exit cycle), close-by-decision (open threads carried as named gaps) or "
                 "close-terminal (the same, and the research terminates without a CRITIC).")
    return "\n".join(printable(x) for x in lines)
