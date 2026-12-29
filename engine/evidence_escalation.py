#!/usr/bin/env python3
"""evidence_escalation.py -- escalations and the decisions that carry (plan 0002 Phase D5).

An escalation pauses the phase: while one is OPEN the gate denies asks and every registry mutation
refuses (`open_registry` without `paused_ok`). The actor runs `escalation show`, pastes the card into
visible text, asks the user with AskUserQuestion, and records the answer verbatim with
`escalation resolve --decision <option> --answer "..."`. The decision is written to the event chain and
carries: a kept lock is pinned (a later FAIL on it is logged, never escalated again), a reopened item
enters the next remediation scope, a continued exit stall restarts its counter, a kept boundary pins
the thread for that territory version, and a closing decision lets `phase close --by-decision` close
the phase with the open threads carried as named gaps. A closing decision is spent by the close that
consumes it; a phase reopened afterwards (an unlock, a corpus recheck) needs a new decision. An
UNRECORDED_ASK (Phase E, reconcile-history) is acknowledged (its out-of-band turns stay out of the evidence and
its unbacked asks stand on the user's word; reconcile stops reporting both) or `retire-claims` (as acknowledge,
and every active claim citing an unbacked ask is retired). A TERMINATE (the actor raises it, T-0002-f-15) ends
the whole flow on `terminate`: every open phase closes by decision with named gaps, an empty open round is
abandoned, outstanding manifests are voided and the flow is marked terminated, with no round or ask needed.

Honor-system by design (plan R5, memory override-by-prompt-not-attestation): nothing here checks that
the actor asked. The control is the protocol rule plus the recorded verbatim answer, which the user
reviews with `escalation list --resolved`.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import copy
import time
from typing import Callable, Dict, List, Optional, Tuple

import evidence_alarm as alarm
import evidence_flow as fl
import evidence_flow_state as fs
import evidence_stall as stall
import evidence_territory as tt
import evidence_transcript as tr
import evidence_use as uz
from evidence_flow_state import ESC_OPEN, ESC_RESOLVED, EscalationKind, Outcome
from evidence_io import DELIM_CLOSE, DELIM_OPEN, Refused, Usage, delimited, now, printable
from evidence_schema import STATUS_ACTIVE, is_locked
from evidence_store import Registry

OPTION_TEXT = {
    "keep-lock": "the witness that locked this content stands; the item is pinned at this hash and a later FAIL on it "
                 "is logged, not escalated",
    "reopen": "the dispute stands; the lock is released and the item enters the next remediation scope under the "
              "disputing verdict",
    "continue": "run another cycle; the counter that raised this escalation restarts",
    "close-by-decision": "stop cycling; `phase close --by-decision <id>` closes the phase with the open threads "
                         "carried as named gaps",
    "close-terminal": "stop cycling and TERMINATE the research: `phase close --by-decision <id>` closes the phase with "
                      "named gaps and the completeness gate opens without a CRITIC CLEAN",
    "keep-boundary": "the thread stays at the corpus boundary for this territory version; a later dispute on it is "
                     "logged, not escalated",
    "reopen-thread": "the thread goes back to OPEN in the next territory version and must be chased",
    "retire": "the item is retired with this escalation as its reason and leaves the remediation",
    "retire-remaining": "every still-FAILED claim or lead of the round is retired with this stall as its reason (it can "
                        "back nothing); FAILED asks and findings leave the remediation; the cycle counter is NOT reset, "
                        "so the next in-round FAIL raises this card again",
    "close": "close the phase by decision (`phase close --by-decision <id>`); the CRITIC still runs before the "
             "deliverable",
    "acknowledge": "the listed server turns were asked out of band and stay out of the evidence; the listed asks "
                   "stand on the user's word; reconcile-history stops reporting both",
    "retire-claims": "as acknowledge, and every active claim citing a listed unbacked ask is retired (locks released, "
                     "dependents re-hashed): an answer no server turn holds carries no evidence",
    "terminate": "TERMINATE the research now: every open phase closes by decision with its named gaps (threads still "
                 "to chase, proposals, remediation items, items no witness judged), outstanding manifests are voided, "
                 "and the completeness gate opens without a CRITIC CLEAN",
    "accept-correction": "apply the correction this card names, through the store's own verbs, lift the pause and "
                         "continue the run; anything it changes is judged again where the flow requires",
}
# Where an option means something different for one kind (plan 0004): (kind, option) -> text.
OPTION_TEXT_BY_KIND = {
    (EscalationKind.STEER, "continue"): "lift the pause and change nothing; the blocked step stays blocked until the "
                                        "state changes",
    (EscalationKind.STEER, "close-by-decision"): "close the card's phase by decision (`phase close --by-decision <id>`) "
                                                 "with its named gaps; the CRITIC still runs before the deliverable",
    (EscalationKind.BUDGET_ALARM, "continue"): "approve the spend and continue; each crossed threshold moves to the "
                                               "current value plus one step, so the next crossing prompts again",
    (EscalationKind.BUDGET_ALARM, "close-by-decision"): "close the card's phase by decision (`phase close "
                                                        "--by-decision <id>`) with its named gaps",
}


def option_text(kind: str, opt: str) -> str:
    """The option's text for this kind: the kind-specific override, else the generic text."""
    return OPTION_TEXT_BY_KIND.get((kind, opt), OPTION_TEXT[opt])


def raise_escalation(reg: Registry, kind: EscalationKind, **detail: object) -> dict:
    """Append an OPEN escalation (the registry is paused from the next load on)."""
    esc = {"id": fs.next_id(reg.flow, "E"), "kind": str(kind), "status": ESC_OPEN, "at": now(), **detail}
    reg.flow.setdefault("escalations", []).append(esc)
    return esc


def _pending_snapshot(reg: Registry) -> dict:
    """What is still in flight when the actor raises an escalation: the remediation FAIL set and the outstanding
    manifests (T-0002-g-R1: the two raise functions recorded these the same way)."""
    return {"open_items": sorted(fs.failed(reg.flow), key=fs.id_order),
            "outstanding": sorted(sha[:12] for sha in fs.outstanding(reg.flow))}


def raise_close_by_decision(reg: Registry, phase: str, note: str) -> dict:
    """The actor asks to close a phase without a clean exit (a user check-in is not permission; this is)."""
    if not note.strip():
        raise Usage("--note must say why the phase should close without a clean exit")
    if fs.phase_closed(reg.flow, phase):
        raise Refused(f"phase {phase} is already closed")
    if not any(r["phase"] == phase for r in reg.flow["rounds"].values()):
        raise Refused(f"phase {phase} has no round")
    esc = raise_escalation(reg, EscalationKind.CLOSE_BY_DECISION, phase=phase, note=note, **_pending_snapshot(reg))
    reg.flow_event("escalation-raise", escalation=esc["id"], kind=esc["kind"], phase=phase)
    return esc


def _open_phases(reg: Registry) -> List[str]:
    """The phases that have a round and are not CLOSED."""
    return sorted(p for p in {r["phase"] for r in reg.flow["rounds"].values()} if not fs.phase_closed(reg.flow, p))


def raise_terminate(reg: Registry, note: str) -> dict:
    """The actor asks to end the whole flow (T-0002-f-15). Refused while another escalation is open (resolve it
    first; EXIT_STALL and CLOSE_BY_DECISION offer close-terminal) or while a round that holds an ask is open
    (close it: an asked round's coverage is part of the record). An empty open round is abandoned on terminate."""
    if not note.strip():
        raise Usage("--note must say why the research should end now")
    if reg.flow.get("terminated"):
        raise Refused("the flow is already terminated")
    if reg.open_escalations():
        raise Refused("another escalation is open; resolve it first")
    n = reg.flow.get("open_round")
    if n is not None and reg.flow["rounds"][str(n)]["asks"]:
        raise Refused(f"round {n} is open and holds asks; close it before raising TERMINATE")
    esc = raise_escalation(reg, EscalationKind.TERMINATE, note=note, open_phases=_open_phases(reg), open_round=n,
                           certified=fs.certificate_stands(reg.data, reg.items_sha()), **_pending_snapshot(reg))
    reg.flow_event("escalation-raise", escalation=esc["id"], kind=esc["kind"])
    return esc


def _releasable(aid: str) -> Tuple[bool, str]:
    """(may this earlier witness be passed over by the user's decision, why): its records cannot be read
    (`tr.Unreadable`) and the transcript has been quiet for the sibling window, or it shows an INFRA_STOP. Any other
    refusal (a symlink, a shadowing Explore definition, not a sidechain) is an integrity signal, never releasable
    (pyreview A Security-Ops / Correctness)."""
    import evidence_verdict as vd  # noqa: PLC0415 -- verdict imports this module; only the quiet window is read
    try:
        run = tr.read_witness(aid)
    except tr.Unreadable as exc:
        _, mtime = tr.transcript_state(aid)
        if mtime is None or time.time() - mtime < vd.SIBLING_QUIET_S:
            return False, f"its transcript does not read yet ({exc}) and may still be writing"
        return True, f"its transcript cannot be read ({exc})"
    except Refused as exc:
        return False, f"its transcript is refused as a witness ({exc}): an integrity problem, not a dead end"
    if run.stop_class == tr.STOP_INFRA:
        return True, f"it died on an infrastructure error ({run.infra_error})"
    return False, "its transcript reads as a witness that did not die; it is the manifest's verdict"


def _check_drop(reg: Registry, corr: dict) -> None:
    items = list(corr.get("items") or [])
    stuck = set(fl.stuck_remediation(reg))
    bad = [i for i in items if i not in stuck]
    if not items or bad:
        raise Refused(f"drop-remediation applies only to remediation items no build can scope; {bad or 'no item'} "
                      f"{'is' if len(bad) == 1 else 'are'} not (stuck now: {sorted(stuck, key=fs.id_order) or 'none'})")


def _check_release(reg: Registry, corr: dict) -> str:
    rec = fl.find_manifest(reg, str(corr.get("manifest") or ""))
    m, aid = rec["manifest"], str(corr.get("agent") or "")
    if rec["status"] != fs.OUTSTANDING:
        raise Refused(f"manifest {m['sha'][:12]} is {rec['status']}; release-witness applies to an OUTSTANDING manifest")
    if aid in fs.died_agents(rec) or fs.run_by_agent(reg.flow, aid) is not None:
        raise Refused(f"agent {aid} is already ingested or recorded as died")
    if aid not in [a for a, _ in tr.sibling_witnesses(fs.render_prompt(m), rec.get("built_at"))]:
        raise Refused(f"agent {aid} is no witness on manifest {m['sha'][:12]}")
    ok, why = _releasable(aid)
    if not ok:
        raise Refused(f"agent {aid} cannot be released: {why}" + (f" (`verdict ingest --agent {aid}`)" if
                                                                   "manifest's verdict" in why else ""))
    return why


def _check_retire(reg: Registry, corr: dict) -> None:
    """finding-retire (pyreview A Correctness Critical / Security-Ops High): only a FAILed finding (in the FAIL set, or
    FAILed by its latest verdict), never one a running witness is judging (the frozen-item rule is integrity), and a
    successor that is active, outside every outstanding manifest and not the finding's own ancestor."""
    f = reg.get_active_finding(str(corr.get("item") or ""))
    fid = f["id"]
    judged = fs.item_outcomes(reg.flow, fid)
    if fid not in fs.failed(reg.flow) and not (judged and judged[-1][1].get("outcome") == Outcome.FAILED):
        raise Refused(f"{fid} is not FAILed; finding-retire corrects a FAILed finding (`finding retire` or `finding edit` "
                      "is the actor's own verb for anything else)")
    reg._guard_outstanding(f, "actor-unlock")
    succ = corr.get("successor")
    if succ is not None:
        s_item = reg.get_active_finding(str(succ))
        if s_item["id"] == fid or s_item["id"] in fl.ancestors(reg, fid):
            raise Usage(f"{succ} cannot succeed {fid} (itself or its own ancestor)")
        reg._guard_outstanding(s_item, "actor-unlock")


def validate_correction(reg: Registry, corr: object) -> Optional[str]:
    """A STEER correction is one of CORRECTION_VERBS on a state the tool's own predicate calls a dead end (plan 0004
    R1): `drop-remediation` only items `stuck_remediation` names, `release-witness` only an un-ingested sibling whose
    records cannot be read (and quiet) or that died on an infrastructure error, `finding-retire` a FAILed finding no
    witness is judging. Checked when the STEER is raised and again when it is applied; a state that moved meanwhile
    refuses. Returns the release reason for `release-witness` (shown on the card), else None."""
    if not isinstance(corr, dict) or corr.get("verb") not in fs.CORRECTION_VERBS:
        raise Usage(f"a correction is one of {list(fs.CORRECTION_VERBS)}")
    if corr["verb"] == "drop-remediation":
        _check_drop(reg, corr)
        return None
    if corr["verb"] == "release-witness":
        return _check_release(reg, corr)
    _check_retire(reg, corr)
    return None


def correction_effect(corr: dict) -> str:
    """The plain effect line of a correction (the tool's own when it raised it)."""
    if corr.get("effect"):
        return str(corr["effect"])
    if corr["verb"] == "drop-remediation":
        return f"drop {corr.get('items')} from the remediation with their hashes recorded on the decision"
    if corr["verb"] == "release-witness":
        return (f"record agent {corr.get('agent')} as no verdict of manifest {corr.get('manifest')}; then `verdict ingest "
                "--agent <the later witness>` ingests the later witness as its verdict")
    succ = f" for its successor {corr['successor']}" if corr.get("successor") else ""
    return (f"retire finding {corr.get('item')}{succ}; it leaves the point of use and every scope, and a FAIL on it "
            "settles once its successor locks (at once when it has none)")


def raise_steer(reg: Registry, blocked: str, note: str, correction: Optional[dict] = None, phase: Optional[str] = None,
                by: str = "actor") -> dict:
    """A STEER (plan 0004 R2): the blocked step, why, and the correction the tool can apply (validated now). Raised by
    the tool from a DeadEnd (`evidence_gate.steer`) or by the actor (`escalation raise --kind STEER`). An identical OPEN
    STEER (same blocked step, same correction) is returned instead of a second card. A phase must have a round, as for
    CLOSE_BY_DECISION; a closed phase is dropped (there is nothing to close)."""
    if not str(note or "").strip():
        raise Usage("--note must say what is blocked and why")
    if phase is not None and not any(r["phase"] == phase for r in reg.flow["rounds"].values()):
        raise Refused(f"phase {phase} has no round")
    if correction is not None:
        why = validate_correction(reg, correction)
        correction = dict(correction, effect=correction_effect(correction), **({"why": why} if why else {}))
    if phase is not None and fs.phase_closed(reg.flow, phase):
        phase = None
    for e in reg.open_escalations():
        if e["kind"] == EscalationKind.STEER and e.get("blocked") == blocked and e.get("correction") == correction:
            return e
    esc = raise_escalation(reg, EscalationKind.STEER, blocked=blocked, note=note, correction=correction, phase=phase,
                           by=by, **_pending_snapshot(reg))
    reg.flow_event("escalation-raise", escalation=esc["id"], kind=esc["kind"], phase=phase)
    return esc


def apply_correction(reg: Registry, esc: dict) -> dict:
    """`accept-correction`: the recorded correction, re-validated, applied through the store's own verbs. Refused while
    another escalation is open (its card's predicted effects would go stale; pyreview A Security-Ops)."""
    corr, eid = esc["correction"], esc["id"]
    others = [e["id"] for e in reg.open_escalations() if e["id"] != eid]
    if others:
        raise Refused(f"{others} are open; resolve them before applying this correction")
    validate_correction(reg, corr)
    verb = corr["verb"]
    if verb == "drop-remediation":
        items = list(corr["items"])
        hashes = {i: reg.find_item(i)[1]["hash"] for i in items if reg.find_item(i)[1] is not None}
        _drop_from_remediation(reg, items)
        return {"verb": verb, "dropped": items, "hashes": hashes}
    if verb == "release-witness":
        rec = fl.find_manifest(reg, str(corr["manifest"]))
        sha, _ = tr.transcript_state(str(corr["agent"]))
        fs.record_death(rec, agent=str(corr["agent"]), by=f"STEER {eid}", cause=fs.DEATH_RELEASED,
                        error=f"released by the user's decision: {corr.get('why') or 'unreadable or dead transcript'}",
                        briefed=True, transcript_sha256=sha)
        return {"verb": verb, "manifest": rec["manifest"]["sha"][:12], "agent": corr["agent"],
                "retry": corr.get("retry"), "transcript_sha256": sha}
    reg.retire_finding(corr["item"], f"STEER {eid}: accept-correction", successor=corr.get("successor"), unlock=True,
                       unlock_reason=f"STEER {eid}: accept-correction")
    return {"verb": verb, "retired": corr["item"], "successor": corr.get("successor"), "settled": fl.settle_retired(reg)}


def find(reg: Registry, eid: str) -> dict:
    """The escalation record with this id, or Usage."""
    esc = fs.find_escalation(reg.flow, eid)
    if esc is None:
        raise Usage(f"no escalation {eid}")
    return esc


# --------------------------------------------------------------------------- the card: one body renderer per kind (g-R1)


def _lock_dispute_body(reg: Registry, esc: dict) -> List[str]:
    _, item = reg.find_item(esc["item"])
    return [f"  item {esc['item']} hash {esc['hash'][:12]} (now {str((item or {}).get('hash'))[:12]}, "
            f"{'locked' if item and is_locked(item) else 'not locked'})",
            f"  locked by verdict {esc['locked_by'].get('verdict')} agent {esc['locked_by'].get('agent')}",
            f"  disputed by verdict {esc['disputed_by']['verdict']} agent {esc['disputed_by']['agent']}: reason "
            f"{esc.get('reason')}; note: {delimited(esc.get('note'), 300)}",
            f"  evidence (re-located by the tool): {delimited(esc.get('evidence'), 400)}",
            f"  item text: {delimited((item or {}).get('text'), 400)}"]


def _exit_stall_body(reg: Registry, esc: dict) -> List[str]:
    return [f"  phase {esc['phase']}: {esc.get('exit_fails')} consecutive exit FAILs (builds {esc.get('builds')})",
            f"  cycle record: `evidence.py cycle-record --phase {esc['phase']}`"]


def _boundary_dispute_body(reg: Registry, esc: dict) -> List[str]:
    return [f"  phase {esc['phase']} territory v{esc.get('version')} thread {delimited(esc['thread'])} is BOUNDARY",
            f"  disputed by verdict {esc['disputed_by']['verdict']}: reason {esc.get('reason')}; note: "
            f"{delimited(esc.get('note'), 300)}", f"  evidence (re-located by the tool): {delimited(esc.get('evidence'), 400)}"]


def _item_stall_body(reg: Registry, esc: dict) -> List[str]:
    lines = [f"  item {esc['item']} FAILed by {len(esc.get('verdicts', []))} remediation witnesses: "
             f"{esc.get('verdicts')}; reasons {esc.get('reasons')}"]
    chain = esc.get("lineage") or []
    if len(chain) > 1:                       # plan 0003 A8: the count ran along the lineage
        lines.append(f"  lineage (newest first): {' <- '.join(chain)}")
        lines += [f"    {f.get('verdict')} FAILed {f.get('item')}: {f.get('reason')}" for f in esc.get("fails") or []]
    return lines


def _round_stall_body(reg: Registry, esc: dict) -> List[str]:
    return [f"  round {esc['round']} (phase {esc.get('phase')}): {esc.get('cycles')} in-round cycles (remediation, tiebreak "
            f"or residue builds {esc.get('builds')}) and the last still FAILed; ceiling {fs.ROUND_STALL_AT}",
            f"  FAIL set of the round: {esc.get('failed') or 'none'}; CONTESTED: {esc.get('contested') or 'none'}",
            f"  cycle record: `evidence.py cycle-record --round {esc['round']}`"
            + (f"; applied: {esc['applied']}" if esc.get("applied") else "")]


def _unrecorded_body(reg: Registry, esc: dict) -> List[str]:
    lines = [f"  server conversation {delimited(esc.get('conversation_id'), 80)}"]
    for t in esc.get("unrecorded") or []:
        lines.append(f"  UNRECORDED server turn {t.get('turn')} (answer sha {str(t.get('answer_sha'))[:12]}): "
                     f"question {delimited(t.get('question'), 300)}")
        x = t.get("attempt")
        if x:                                         # plan 0004 B4: the actor's own failed ask, named, never absorbed
            lines.append(f"    matches failed attempt {x.get('id')} of round {x.get('round')} at {x.get('at')}: "
                         f"{delimited(x.get('error'), 200)}; if that call is the only source of this turn, acknowledge")
    for u in esc.get("unbacked") or []:
        lines.append(f"  UNBACKED ask {u.get('ask')} (round {u.get('round')}): {delimited(u.get('reason'), 300)}")
    return lines


def _close_by_decision_body(reg: Registry, esc: dict) -> List[str]:
    return [f"  phase {esc['phase']}: the actor asks to close without a clean exit. Note: {delimited(esc.get('note'), 400)}",
            f"  open remediation items {esc.get('open_items') or 'none'}; outstanding manifests "
            f"{esc.get('outstanding') or 'none'}",
            _gaps_line(esc["phase"], _card_gaps(reg, esc, esc["phase"]))]


def _terminate_body(reg: Registry, esc: dict) -> List[str]:
    lines = [f"  the actor asks to END THE FLOW. Note: {delimited(esc.get('note'), 400)}",
             f"  CRITIC certificate standing at raise: {esc.get('certified')}; open round {esc.get('open_round')}; "
             f"outstanding manifests {esc.get('outstanding') or 'none'}; open remediation items "
             f"{esc.get('open_items') or 'none'}",
             f"  open phases {esc.get('open_phases') or 'none'} (each closes by decision with these gaps):"]
    return lines + [_gaps_line(p, _card_gaps(reg, esc, p)) for p in esc.get("open_phases") or []]


def _steer_body(reg: Registry, esc: dict) -> List[str]:
    corr = esc.get("correction")
    lines = [f"  blocked step: {delimited(esc.get('blocked'), 200)} (raised by the {esc.get('by') or 'actor'}"
             + (f", phase {esc['phase']}" if esc.get("phase") else "") + ")",
             f"  why: {delimited(esc.get('note'), 600)}"]
    if corr:
        args = ", ".join(f"{k} {v}" for k, v in sorted(corr.items()) if k not in ("verb", "effect", "why"))
        lines.append(f"  correction the tool can apply: {corr['verb']} ({args}): {delimited(corr.get('effect'), 400)}")
        if corr.get("why"):
            lines.append(f"  why it is releasable (re-checked when applied): {delimited(corr['why'], 400)}")
    else:
        lines.append("  correction the tool can apply: none recorded (accept-correction is not offered)")
    lines.append(f"  open remediation items {esc.get('open_items') or 'none'}; outstanding manifests "
                 f"{esc.get('outstanding') or 'none'}")
    return lines + (trajectory_lines(reg) if esc["status"] == ESC_OPEN else [])


def _budget_alarm_body(reg: Registry, esc: dict) -> List[str]:
    table = alarm.tally(reg) if esc["status"] == ESC_OPEN else None       # a resolved card keeps the table it was decided on
    return alarm.card_lines(esc, table) + ([f"  phase {esc['phase']} (close-by-decision closes it)"] if esc.get("phase")
                                           else []) + (trajectory_lines(reg) if esc["status"] == ESC_OPEN else [])


def trajectory_lines(reg: Registry) -> List[str]:
    """The open-work trajectory an alarm or STEER card carries (plan 0006 J, C-2; memory `budget-cards-need-endpoint`):
    per mapped phase, the OPEN thread count now and after every COVER pass, the chase rounds each OPEN thread has had,
    the cap that bounds them and the worst case it implies, and the open round's undisposed leads. The dispatcher
    answers "converging or stuck" from these lines and names a staged stop point; it never assembles them by hand."""
    import evidence_next as nx  # noqa: PLC0415 -- evidence_next imports this module
    lines = ["  trajectory (converging when the OPEN counts fall and each chase closes its thread):"]
    for phase, t in sorted((reg.flow.get("territory") or {}).items()):
        threads = t.get("threads") or {}
        open_now = fs.threads_to_chase(t)
        lines.append(f"    {phase} territory v{t.get('version')}: {len(open_now)} OPEN of {len(threads)} thread(s)")
        for jid, j in fs.jobs_in_order(reg.flow):
            if j.get("role") != fs.Role.COVER or j.get("phase") != phase:
                continue
            a = (j.get("applied") or {}).get(fs.SECTION_COVER) or {}
            lines.append(f"      COVER {jid} ({j.get('result')}): backed {len(a.get('backed') or {})}, left OPEN "
                         f"{len(a.get('left_open') or {})}, unbacked {len(a.get('unbacked') or {})}"
                         + (f" -> territory v{a.get('version')}" if a.get("version") else ""))
        worst = 0
        for label in open_now:
            rounds = nx._chase_rounds(reg, label)
            left = max(0, nx.CHASE_ROUNDS_STEER - len(rounds))
            worst += left
            lines.append(f"      OPEN {delimited(label, 120)}: chase round(s) so far {rounds or 'none'}; "
                         f"{left} more before the STEER cap")
        if open_now:
            lines.append(f"      bound: a thread still OPEN after {nx.CHASE_ROUNDS_STEER} chase rounds is a STEER; at most "
                         f"{worst} more chase round(s) on the OPEN threads, then the judging exit (`report` says whether "
                         "one ran)")
    n = reg.flow.get("open_round")
    if n is not None:
        rnd = reg.flow["rounds"].get(str(n)) or {}
        cands = fl.dispose_candidates(reg, rnd) if rnd else {}
        lines.append(f"    open round {n} ({delimited(rnd.get('purpose'), 120)}): asks {len(rnd.get('asks') or [])}, "
                     f"lead(s) still to dispose {len(cands)}")
    return lines


# The body lines of each kind's card, below the header and above the options (keyed by the persisted kind string).
_CARD_BODY: Dict[str, Callable[[Registry, dict], List[str]]] = {
    EscalationKind.LOCK_DISPUTE: _lock_dispute_body, EscalationKind.EXIT_STALL: _exit_stall_body,
    EscalationKind.BOUNDARY_DISPUTE: _boundary_dispute_body, EscalationKind.ITEM_STALL: _item_stall_body,
    EscalationKind.UNRECORDED_ASK: _unrecorded_body, EscalationKind.CLOSE_BY_DECISION: _close_by_decision_body,
    EscalationKind.TERMINATE: _terminate_body, EscalationKind.ROUND_STALL: _round_stall_body,
    EscalationKind.STEER: _steer_body, EscalationKind.BUDGET_ALARM: _budget_alarm_body,
}


# --------------------------------------------------------------------------- option-effect prediction (plan 0004 R3)


def _cap(text: str, n: int) -> str:
    """A refusal shortened for a card line without leaving a delimited span open (pyreview A Security-Ops)."""
    if len(text) <= n:
        return text
    cut = text[:n]
    if cut.count(DELIM_OPEN) > cut.count(DELIM_CLOSE):
        cut += DELIM_CLOSE
    return cut + " ..."


def _state_line(sim: Registry) -> str:
    """What a registry leaves open: the remediation, the point of use no witness locked (named gaps excepted), the open
    phases, the escalations still pausing it, and whether the CRITIC would build."""
    use = uz.point_of_use(sim)
    gaps = uz.named_gap_items(sim)
    unlocked = [i for i in uz.unlocked_at_use(sim, use) if i not in gaps]
    paused = [e["id"] for e in sim.open_escalations()]
    try:
        fl.build_critic(sim)
        critic = "CRITIC buildable"
    except (Refused, Usage) as exc:
        critic = f"CRITIC refused ({_cap(str(exc), 160)})"
    return (f"leaves remediation {sorted(fs.failed(sim.flow), key=fs.id_order) or 'none'}, point of use unlocked "
            f"{unlocked or 'none'}, open phases {_open_phases(sim) or 'none'}"
            + (f", still paused by {paused}" if paused else "") + (", flow TERMINATED" if sim.flow.get("terminated") else "")
            + f"; {critic}")


def predict(reg: Registry, esc: dict) -> Dict[str, str]:
    """For every option of an OPEN escalation, what the registry would leave open after it (plan 0004 R3), computed by
    applying the option with the same functions on a deep copy: `resolve`, then for a closing decision the
    `phase close --by-decision` it carries. Nothing is written; a refusal is shown as such."""
    out: Dict[str, str] = {}
    for opt in fs.options_for(esc):
        sim = Registry(reg.root, copy.deepcopy(reg.data))
        try:
            resolve(sim, esc["id"], opt, "(prediction)")
            if opt in fs.CLOSING_DECISIONS and esc.get("phase"):
                close_by_decision(sim, esc["id"])
            out[opt] = _state_line(sim)
        except (Refused, Usage) as exc:
            out[opt] = f"refused: {_cap(str(exc), 240)}"
        except Exception as exc:  # noqa: BLE001 -- a prediction never blocks the card; say it failed
            out[opt] = f"prediction failed ({type(exc).__name__}: {str(exc)[:120]})"
    return out


def card(reg: Registry, esc: dict) -> str:
    """The evidence card and option list the actor pastes into visible text before asking the user. Every
    third-party string (item text, thread label, witness note, the recorded answer) is delimited data. An OPEN card ends
    with the computed effect of each option (plan 0004 R3), so one decision needs one prompt."""
    kind = esc["kind"]
    lines = [f"ESCALATION {esc['id']} {kind} ({esc['status']}, raised {esc['at']})"]
    lines += _CARD_BODY[kind](reg, esc)
    lines.append("  options:")
    for opt in fs.options_for(esc):
        lines.append(f"    {opt}: {option_text(kind, opt)}")
    if esc["status"] == ESC_OPEN:
        lines.append("  effect of each option (computed on a copy of the registry; nothing is applied):")
        lines += [f"    {opt}: {effect}" for opt, effect in predict(reg, esc).items()]
    if esc["status"] == ESC_RESOLVED:
        lines.append(f"  RESOLVED {esc.get('resolved_at')}: {esc.get('decision')}; answer: {delimited(esc.get('answer'), 600)}"
                     + (f"; consumed by the close of phase {esc['consumed_by_close'].get('phase')} at "
                        f"{esc['consumed_by_close'].get('at')}" if esc.get("consumed_by_close") else ""))
    return "\n".join(printable(x) for x in lines)


def _open_remediation(reg: Registry, phase: Optional[str]) -> dict:
    rem = reg.flow.get("remediation")
    if rem is None:
        rem = reg.flow["remediation"] = {"opened_at": now(), "phase": phase, "verdicts": [], "failed": {}}
    return rem


def _apply_lock_dispute(reg: Registry, esc: dict, decision: str) -> None:
    _, item = reg.find_item(esc["item"])
    if item is None:
        return
    if decision == "keep-lock":
        if is_locked(item) and item["hash"] == esc["hash"]:
            reg.set_lock(item, dict(item["lock"], pinned_by=esc["id"]), f"pinned by {esc['id']} (keep-lock)")
        return
    if is_locked(item):
        reg.set_lock(item, None, f"reopened by {esc['id']}")
    vid = esc["disputed_by"]["verdict"]
    rem = _open_remediation(reg, reg.flow["verdicts"][vid].get("phase"))
    if vid not in rem["verdicts"]:
        rem["verdicts"].append(vid)
    rem["failed"][esc["item"]] = {"verdict": vid, "hash": item["hash"], "reason": esc.get("reason"),
                                  "severity": "major", "escalation": esc["id"]}


def _apply_item_stall(reg: Registry, esc: dict, decision: str) -> None:
    if decision != "retire":
        return
    iid = esc["item"]
    kind, item = reg.find_item(iid)
    if kind not in ("claim", "finding"):
        raise Refused(f"{iid} is a {kind}; `retire` applies to claims and findings. Choose continue and fix the item instead")
    # An item the actor already retired (its fix lives in successors) is immutable: the decision only drops it
    # from the remediation, which is what `retire` promises (T-0002-g-15).
    if item.get("status") == STATUS_ACTIVE and kind == "claim":
        reg.retire_claim(iid, f"ITEM_STALL {esc['id']}: retired by decision", unlock=True,
                         unlock_reason=f"ITEM_STALL {esc['id']}: decision {decision}", by=f"decision {esc['id']}")
    elif item.get("status") == STATUS_ACTIVE:                 # plan 0004 A3: a finding retires the same way
        reg.retire_finding(iid, f"ITEM_STALL {esc['id']}: retired by decision", unlock=True,
                           unlock_reason=f"ITEM_STALL {esc['id']}: decision {decision}")
    _drop_from_remediation(reg, [iid])
    esc["settled"] = fl.settle_retired(reg)          # its retired predecessors have no active successor left (A5)


def _apply_unrecorded(reg: Registry, esc: dict, decision: str) -> None:
    """Both options acknowledge what the reconcile found; `retire-claims` also retires the claims that cite an
    unbacked ask (an answer no server turn holds is no evidence)."""
    rec = reg.flow.setdefault("reconcile", {})
    rec["acknowledged_turns"] = sorted(set(rec.get("acknowledged_turns") or [])
                                       | {t["key"] for t in esc.get("unrecorded") or []})
    unbacked = {u["ask"] for u in esc.get("unbacked") or []}
    rec["acknowledged_asks"] = sorted(set(rec.get("acknowledged_asks") or []) | unbacked, key=fs.id_order)
    if decision != "retire-claims":
        return
    retired = []
    for cid, c in sorted(reg.claims.items(), key=lambda kv: fs.id_order(kv[0])):
        if c.get("status") == STATUS_ACTIVE and (c.get("origin") or {}).get("ask") in unbacked:
            reg.retire_claim(cid, f"UNRECORDED_ASK {esc['id']}: cites an ask no server turn holds", unlock=True,
                             unlock_reason=f"UNRECORDED_ASK {esc['id']}: decision {decision}", by=f"decision {esc['id']}")
            retired.append(cid)
    esc["retired"] = retired
    _drop_from_remediation(reg, retired)


def _drop_from_remediation(reg: Registry, ids: List[str]) -> None:
    fs.drop_failed(reg.flow, ids)


def _apply_exit_stall(reg: Registry, esc: dict, decision: str) -> None:
    if decision == "continue":
        reg.flow.setdefault("exit_fails", {})[esc["phase"]] = 0


def _apply_boundary_dispute(reg: Registry, esc: dict, decision: str) -> None:
    if decision == "keep-boundary":
        tt.pin_thread(reg, esc["phase"], esc["thread"], esc["id"])
    else:
        tt.reopen_thread(reg, esc["phase"], esc["thread"], esc["id"])


def _apply_round_stall(reg: Registry, esc: dict, decision: str) -> None:
    """ROUND_STALL (plan 0003 A9): `continue` restarts the round's cycle counter; `retire-remaining` retires every
    still-FAILED claim or lead of the round (evidence_stall.retire_remaining) and leaves the counter where it is."""
    if decision == "continue":
        fl.round_record(reg, esc["round"])["cycles"] = 0
        return
    stall.retire_remaining(reg, esc)


def _apply_nothing(reg: Registry, esc: dict, decision: str) -> None:
    """A decision that carries through a later user-only step (`phase close --by-decision`), or TERMINATE, whose
    `terminate` is applied by `resolve` AFTER the resolve event so the chain reads the decision first."""


def _apply_steer(reg: Registry, esc: dict, decision: str) -> None:
    """STEER (plan 0004 R2): `accept-correction` applies the recorded correction (re-validated); `continue` lifts the
    pause only; `close-by-decision` carries to `phase close`; `terminate` runs after the resolve event."""
    if decision == "accept-correction":
        esc["applied"] = apply_correction(reg, esc)


def _apply_budget_alarm(reg: Registry, esc: dict, decision: str) -> None:
    """BUDGET_ALARM (plan 0004 R4): every answer moves each crossed threshold up a step; `close-by-decision` then carries
    to `phase close` and `terminate` runs after the resolve event."""
    # Every answer moves the crossed thresholds (pyreview A Correctness): a close-by-decision never spent by
    # `phase close`, or a terminate, must not leave a key that never alarms again.
    esc["applied"] = {"thresholds": alarm.raise_thresholds(reg, esc)}


# What each kind's decision applies before the resolve event (T-0002-g-R1). A `terminate` (TERMINATE, STEER,
# BUDGET_ALARM) runs after the event, inside `resolve`, so the chain reads the decision, then the flow-terminate.
_APPLY: Dict[str, Callable[[Registry, dict, str], None]] = {
    EscalationKind.LOCK_DISPUTE: _apply_lock_dispute, EscalationKind.EXIT_STALL: _apply_exit_stall,
    EscalationKind.BOUNDARY_DISPUTE: _apply_boundary_dispute, EscalationKind.ITEM_STALL: _apply_item_stall,
    EscalationKind.ROUND_STALL: _apply_round_stall, EscalationKind.UNRECORDED_ASK: _apply_unrecorded,
    EscalationKind.CLOSE_BY_DECISION: _apply_nothing, EscalationKind.TERMINATE: _apply_nothing,
    EscalationKind.STEER: _apply_steer, EscalationKind.BUDGET_ALARM: _apply_budget_alarm,
}


def resolve(reg: Registry, eid: str, decision: str, answer: str) -> dict:
    """Record the user's decision (one of the escalation's own options) with the verbatim answer, apply what
    carries, and lift the pause. Runs under `open_registry(paused_ok=True)`."""
    esc = find(reg, eid)
    if esc["status"] != ESC_OPEN:
        raise Refused(f"{eid} is already {esc['status']} ({esc.get('decision')})")
    options = fs.options_for(esc)
    if decision not in options:
        raise Usage(f"--decision must be one of {list(options)} for a {esc['kind']}")
    if not answer.strip():
        raise Usage("--answer must carry the user's answer verbatim")
    esc.update(status=ESC_RESOLVED, decision=decision, answer=answer, resolved_at=now())
    kind = esc["kind"]
    _APPLY[kind](reg, esc, decision)
    reg.flow_event("escalation-resolve", escalation=eid, kind=kind, decision=decision)
    # After the resolve event on purpose: the chain then reads the decision first, then the flow-terminate it caused.
    if kind in fs.TERMINATING_KINDS and decision == "terminate":
        terminate(reg, esc)
    return esc


def listing(reg: Registry, resolved: bool) -> List[dict]:
    """The OPEN escalations, or the RESOLVED ones."""
    return [e for e in reg.flow.get("escalations", []) if (e["status"] == ESC_RESOLVED) == resolved]


# --------------------------------------------------------------------------- phase close


def _closing_escalation(reg: Registry, eid: str) -> dict:
    """The resolved escalation whose closing decision is still unspent, or Refused."""
    esc = find(reg, eid)
    if esc["status"] != ESC_RESOLVED or esc.get("decision") not in fs.CLOSING_DECISIONS:
        raise Refused(f"{eid} carries no closing decision ({esc['status']}, {esc.get('decision')}); resolve it with "
                      "close-by-decision, close or close-terminal first")
    if esc.get("consumed_by_close"):
        raise Refused(f"{eid} already closed phase {esc['consumed_by_close'].get('phase')} at "
                      f"{esc['consumed_by_close'].get('at')}; a decision closes a phase once")
    phase = esc.get("phase")
    if not phase:
        raise Refused(f"{eid} names no phase")
    reopened = fs.latest_reopen(fs.phase_record(reg.flow, phase)) or {}      # one read path for the history (0005 B)
    if reopened and str(reopened.get("at") or "") > str(esc.get("resolved_at") or ""):
        raise Refused(f"phase {phase} was reopened ({reopened.get('by')}) after {eid} was decided; the reopened item "
                      "must be judged, or the user must decide again")
    return esc


def _remediation_items(reg: Registry, phase: str) -> List[str]:
    # The phase's remediation items are selected by membership (never by the remediation record's stamp: a cross-phase
    # dispute stamps it with the disputing verdict's phase) and by the FAILing verdict's phase: a backing claim from
    # another phase that this phase's exit FAILed is this phase's to carry (pyreview Phase B C1), or the remediation
    # outlives the decision closure and blocks the CRITIC for good.
    # Plan 0004 A3 (d-7): an item whose every other phase is already CLOSED is carried by this closure too (G2's F2: a
    # FINDING FAIL has no phase and a finding from before A3 belongs to its supports' phases, both closed by exit), or it
    # outlives every decision closure and blocks the CRITIC for good. The card shows it before the user decides.
    rem = fs.failed(reg.flow)

    def carried(iid: str, f: dict) -> bool:
        phases = reg.phases_of([iid])
        if phase in phases or (reg.flow["verdicts"].get(f.get("verdict")) or {}).get("phase") == phase:
            return True
        return all(fs.phase_closed(reg.flow, p) for p in phases if p != phase)
    return sorted((iid for iid, f in rem.items() if carried(iid, f)), key=fs.id_order)


def phase_gaps(reg: Registry, phase: str) -> Dict[str, object]:
    """What a phase closed without a clean exit carries as named gaps: threads still to chase, locating
    proposals, its remediation items, and the items at the point of use no witness has locked that are not in
    remediation (`unwitnessed`, T-0002-f-16; plan 0003 D1: the phase's backing, findings and their supports, from any
    phase), plus how many of the phase's exploration items no witness judged (`exploration`, expected under D1).
    `hashes` records every carried item as the decision saw it (pyreview Phase B S1): the CRITIC exempts a gap item
    only while its hash still matches."""
    t = fs.territory(reg.flow, phase)
    items = _remediation_items(reg, phase)
    in_remediation = set(items)
    use = uz.point_of_use(reg)
    members = {iid for ids in fl.phase_members(reg, phase).values() for iid in ids}
    candidates = {iid: [] for iid in (members | set(uz.backing_use(reg, phase))) - in_remediation}
    unlocked = uz.unlocked_at_use(reg, candidates)
    unwitnessed = [iid for iid in unlocked if iid in use]
    exploration = sum(1 for iid in unlocked if iid not in use and iid in members)
    hashes = {iid: reg.find_item(iid)[1]["hash"] for iid in items + unwitnessed if reg.find_item(iid)[1] is not None}
    return {"threads": fs.threads_to_chase(t), "proposals": sorted(fs.proposals(t)), "items": items,
            "unwitnessed": unwitnessed, "exploration": exploration, "hashes": hashes}


def _gaps_line(phase: str, gaps: Dict[str, object]) -> str:
    return (f"  phase {phase} named gaps: threads {[delimited(x, 120) for x in gaps['threads']] or 'none'}; proposals "
            f"{[delimited(x, 120) for x in gaps['proposals']] or 'none'}; remediation items {gaps['items'] or 'none'}; "
            f"never witnessed (point of use) {gaps['unwitnessed'] or 'none'}; unwitnessed exploration items "
            f"{gaps.get('exploration', 0)}")


def _card_gaps(reg: Registry, esc: dict, phase: str) -> Dict[str, List[str]]:
    """The gaps a card shows: the ones recorded on the escalation when it closed the phase (they survive a later
    reopen of the phase), else the live preview."""
    recorded = (esc.get("consumed_by_close") or {}).get("gaps") or ((esc.get("applied") or {}).get("gaps") or {}).get(phase)
    return recorded if recorded is not None else phase_gaps(reg, phase)


def _void_outstanding(reg: Registry, reason: str, phase: Optional[str] = None) -> List[str]:
    """Void the outstanding manifests (of one phase, or all of them); return their full shas."""
    voided = []
    for sha, rec in fs.outstanding(reg.flow).items():
        if phase is None or rec["manifest"].get("phase") == phase:
            rec.update(status=fs.VOID, voided_at=now(), void_reason=reason)
            voided.append(sha)
    return voided


def _close_phase(reg: Registry, phase: str, esc: dict) -> dict:
    """Close one phase by esc's decision: void its outstanding manifests, drop its remediation items, record
    the named gaps. The record keeps 12-char voided shas, `voided_full` the full ones for the event. The caller
    checks the preconditions and writes the event."""
    eid = esc["id"]
    voided = _void_outstanding(reg, f"phase closed by decision {eid}", phase)
    gaps = phase_gaps(reg, phase)
    _drop_from_remediation(reg, gaps["items"])
    prev = fs.phase_record(reg.flow, phase)
    record = dict(prev, status=fs.PHASE_CLOSED, reopened=None,
                  closed={"by": "decision", "escalation": eid, "decision": esc["decision"], "answer": esc.get("answer"),
                          "at": now(), "gaps": gaps, "voided": [s[:12] for s in voided]})
    reg.flow.setdefault("phases", {})[phase] = record
    return dict(record, voided_full=voided)


def close_by_decision(reg: Registry, eid: str) -> dict:
    """Close a phase on a recorded closing decision: the threads still to chase, locating proposals, the
    phase's remediation items and its never-witnessed point-of-use items are carried as named gaps (with their hashes);
    outstanding manifests of the phase are voided; the decision is spent; no later witness reopens it (a round or an
    exit of the phase refuses; a FINDING or REMEDIATION build still reaches the phase's items at the point of use,
    plan 0003 D1, and a FAIL there is remediated under no phase). A `close-terminal` decision also marks the research
    terminated, which the completeness gate reads instead of a CRITIC CLEAN."""
    esc = _closing_escalation(reg, eid)
    phase = esc["phase"]
    if fs.phase_closed(reg.flow, phase):
        raise Refused(f"phase {phase} is already closed")
    if reg.open_escalations():
        raise Refused("another escalation is open; resolve it before closing the phase")
    if reg.flow.get("open_round") is not None and reg.flow["rounds"][str(reg.flow["open_round"])]["phase"] == phase:
        raise Refused(f"round {reg.flow['open_round']} of phase {phase} is open; close it first")
    record = _close_phase(reg, phase, esc)
    terminal = esc["decision"] in fs.TERMINAL_DECISIONS
    esc["consumed_by_close"] = {"phase": phase, "at": record["closed"]["at"], "gaps": record["closed"]["gaps"]}
    if terminal:
        reg.flow["terminated"] = {"phase": phase, "escalation": eid, "at": now()}
    reg.flow_event("phase-close", phase=phase, by="decision", escalation=eid, terminal=terminal,
                   gaps=record["closed"]["gaps"], voided=record.pop("voided_full"))
    return record


def terminate(reg: Registry, esc: dict) -> dict:
    """Apply a recorded `terminate` (T-0002-f-15): abandon an empty open round, close every open phase by this
    decision with named gaps, void every outstanding manifest left (a CRITIC's has no phase), clear the
    remediation and mark the flow terminated. Runs inside `resolve`, so a refusal records nothing."""
    eid = esc["id"]
    others = [e["id"] for e in reg.open_escalations() if e["id"] != eid]
    if others:
        raise Refused(f"{others} opened since {eid} was raised; resolve them before terminating")
    n = reg.flow.get("open_round")
    if n is not None:
        rnd = reg.flow["rounds"][str(n)]
        if rnd["asks"]:
            raise Refused(f"round {n} holds asks; close it before terminating")
        rnd.update(status=fs.ROUND_CLOSED, closed_at=now(), abandoned={"by": eid})
        reg.flow["open_round"] = None
    closed = _open_phases(reg)
    records = {phase: _close_phase(reg, phase, esc) for phase in closed}
    rest = _void_outstanding(reg, f"flow terminated by {eid}")
    voided = [sha[:12] for sha in rest]
    reg.flow["remediation"] = None
    at = now()
    reg.flow["terminated"] = {"scope": "flow", "escalation": eid, "at": at, "phases_closed": closed,
                              "abandoned_round": n, "voided": voided,
                              "certified": fs.certificate_stands(reg.data, reg.items_sha())}
    esc["applied"] = {"at": at, "phases_closed": closed, "gaps": {p: r["closed"]["gaps"] for p, r in records.items()}}
    reg.flow_event("flow-terminate", escalation=eid, phases=closed, abandoned_round=n,
                   voided=[sha for r in records.values() for sha in r["voided_full"]] + rest)
    return reg.flow["terminated"]


def record_map(reg: Registry, phase: str, build: str, verdicts: List[str]) -> dict:
    """Called by ingest when every shard of a mapping exit build (exit #1) passed: the map is recorded on the
    phase and the phase stays OPEN (T-0002-f-11). The next exit judges the frozen threads once they are backed."""
    rec = reg.flow.setdefault("phases", {}).setdefault(phase, {"status": fs.PHASE_OPEN})
    t = fs.territory(reg.flow, phase)
    rec["mapped"] = {"build": build, "verdicts": verdicts, "version": t["version"] if t else None, "at": now()}
    return rec


def close_by_exit(reg: Registry, phase: str, build: str, verdicts: List[str]) -> dict:
    """Called by ingest when every shard of a judging exit build passed: the phase is CLOSED by exit."""
    prev = fs.phase_record(reg.flow, phase)
    record = dict(prev, status=fs.PHASE_CLOSED, reopened=None,
                  closed={"by": "exit", "build": build, "verdicts": verdicts, "at": now()})
    reg.flow.setdefault("phases", {})[phase] = record
    return record


def render_list(items: List[dict]) -> str:
    """One line per escalation for `escalation list`."""
    if not items:
        return "none"
    return "\n".join(printable(f"{e['id']} {e['kind']} {e['status']} {e.get('item') or e.get('phase') or ''} "
                               f"{('-> ' + e['decision']) if e.get('decision') else ''}".rstrip()) for e in items)


def gaps_of(reg: Registry, phase: str) -> Optional[dict]:
    """The named gaps a phase closed by decision carries, or None."""
    rec = fs.phase_record(reg.flow, phase)
    return (rec.get("closed") or {}).get("gaps")
