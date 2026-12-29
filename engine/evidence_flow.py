#!/usr/bin/env python3
"""evidence_flow.py -- rounds, manifests and the gate projection (plan 0002 Phase C; verdict ingest moved to
evidence_verdict in Phase D, T-0002-c-R2; the vocabulary lives in evidence_flow_state, T-0002-c-R1).

The 10/6/4 invariant made mechanical: a witness PASS locks exactly the content it judged, a locked
and unchanged item never enters a later scope, a remediation scope is the FAIL set plus its lineage
successors and nothing else, and a FAIL against a locked, unchanged item never changes its state:
it raises a LOCK_DISPUTE that pauses the phase until the user resolves it.

State lives in the registry's `flow` block (bound into the event chain by `flow_event`, so a
hand-edited round or a deleted escalation fails integrity) and in each item's `lock` (bound by lock
events). `gate_block` is the projection witness-state carries for the hooks.

  round open / ask / eval / close        rounds: asks registered, each ask's bidirectional eval, leads disposed
  manifest build --round [--full]|--finding F|--findings|--remediate [V]|--tiebreak|--exit|--critic
                                         the scope a witness judges, item hashes bound into the sha
  manifest void SHA                      an OUTSTANDING manifest built on a wrong scope is voided (never judged)

Plan 0003 Phase A (loop controls): no scope of any role holds a PENDING-graded or RETIRED item; a remediation
scopes the whole FAIL set at once (`--remediate` with no verdict) and settles a retired FAIL-set item once its
successors are locked; a FAIL that contradicts a prior PASS at the same content and grade is CONTESTED and goes to
one TIEBREAK manifest; every remediation, tiebreak or residue build counts as one in-round cycle (ROUND_STALL at the
ceiling, raised by ingest); asks and new rounds continue while a remediation is open (exits, the CRITIC and the
tiebreak-free quiet they need still refuse).

Plan 0003 Phase B (verification at the point of use, D1): a round closes on a recorded eval per ask and disposed
leads, never on sentence coverage; its witness is one non-blocking calibration sample (`--full` widens it); a
FINDING manifest judges a finding with its unlocked supports; the EXIT scope is the territory's unlocked backing; the
CRITIC needs every item at the point of use locked (evidence_use) and lists the unwitnessed exploration items. An item
at the point of use (or descending from one) is witnessable even when its own phase is CLOSED.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import re
import secrets
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import DefaultDict, Dict, Iterable, List, Optional, Set, Tuple

import evidence_draft as dr
import evidence_flow_state as fs
import evidence_sample as sm
import evidence_text as et
import evidence_use as uz
from evidence_corpus import Corpus
from evidence_flow_state import CYCLE_ROLES, OUTSTANDING, ROUND_ASK_CAP, SCOPE_KEYS, Outcome, Reason, Role, Scope, id_order
from evidence_io import DeadEnd, Refused, Usage, canonical_hash, delimited, now
from evidence_schema import ITEM_KINDS, STATUS_ACTIVE, STATUS_RETIRED, Grade, LeadDisposition, is_locked
from evidence_store import Registry

SHARD_SIZE = 30            # items per witness (plan: about 30 claims per parallel Explore witness)
CLAIMS_SHARD = 40          # drafted specs per ASK worker shard (plan 0006 A2): a longer draft adds CLAIMS-only shards
PHASE_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,15}")   # a phase label as `round open --phase` accepts it
MANIFEST_SCHEMA = 1
PASSING = (Outcome.LOCKED, Outcome.PASS_RECORDED)    # the outcomes that are a witness PASS on an item


# --------------------------------------------------------------------------- small helpers


def round_record(reg: Registry, n: int) -> dict:
    """Round n's record, or Usage."""
    rnd = reg.flow["rounds"].get(str(n))
    if rnd is None:
        raise Usage(f"no round {n}")
    return rnd


def open_round_record(reg: Registry) -> dict:
    """The open round's record; refused when no round is open."""
    n = reg.flow.get("open_round")
    if n is None:
        raise Refused("no round is open; `round open --phase P --purpose TXT` first")
    return round_record(reg, n)


def outstanding(reg: Registry) -> Dict[str, dict]:
    """Manifest records still waiting for their verdict, by sha."""
    return fs.outstanding(reg.flow)


def _scoped_ids(manifest: dict) -> Set[str]:
    return {iid for _, key in SCOPE_KEYS for iid in manifest["scope"].get(key, {})}


def _lead_kind(ld: dict) -> Optional[str]:
    return (ld.get("disposition") or {}).get("kind")


def _require_phase_open(reg: Registry, phase: Optional[str]) -> None:
    if phase is not None and fs.phase_closed(reg.flow, phase):
        closed = fs.phase_record(reg.flow, phase).get("closed") or {}
        raise Refused(f"phase {phase} is CLOSED ({closed.get('by')}, {closed.get('at')}); a closed phase takes no "
                      "round, manifest or verdict")


def reopen_phase(reg: Registry, phase: str, reason: str) -> dict:
    """`phase reopen` (plan 0005 A7): a CLOSED phase back to OPEN by the actor's recorded reason, which is what
    OBSERVER-PROTOCOL §7 step 4 and §8 step 2 already describe as possible. Refused while the flow is terminated, the
    phase is not CLOSED, one of its manifests is outstanding or any escalation is open. Nothing is deleted: the exit
    verdicts and `exit_fails` stay, the territory keeps its version (the next judging exit re-judges it), and the
    record keeps the closure it reopened; the CRITIC certificate is voided (the registry it described has changed)."""
    if not str(reason or "").strip():
        raise Usage("phase reopen needs --reason (it is printed on the record beside the exit attempts)")
    if reg.flow.get("terminated"):
        raise Refused("the research is TERMINATED; no phase reopens")
    rec = fs.phase_record(reg.flow, phase)
    if not fs.phase_closed(reg.flow, phase):
        raise Refused(f"phase {phase} is {rec.get('status') or fs.PHASE_OPEN}; only a CLOSED phase reopens")
    busy = sorted(sha[:12] for sha, r in fs.outstanding(reg.flow).items() if r["manifest"].get("phase") == phase)
    if busy:
        raise Refused(f"phase {phase} has outstanding manifest(s) {busy}; ingest or void them first")
    open_esc = reg.open_escalations()
    if open_esc:
        raise Refused(f"escalation(s) {[e['id'] for e in open_esc]} are open; resolve them first")
    entry = {"kind": fs.REOPEN_ACTOR, "by": "actor", "reason": str(reason).strip(), "at": now()}
    out = reg.reopen_phase_record(phase, entry)                       # T-0005-a-R3: one writer for both reopen kinds
    reg.flow_event("phase-reopen", phases=[phase], by="actor", reason=entry["reason"])
    return out


def asks_allowed(reg: Registry) -> Tuple[bool, str]:
    """The one predicate behind `round ask` and the gate's `asks_allowed`: an open round under its cap and no
    escalation open. (allowed, why not). An open remediation no longer refuses (plan 0003 A11): a scope is a set of
    ids and hashes and a new ask is never in a FAIL set, so remediation proceeds on disk while research continues;
    exits, the CRITIC and new builds of the same round still require quiet where they need it."""
    n = reg.flow.get("open_round")
    if n is None:
        return False, "no round is open; `round open --phase P --purpose TXT` first"
    if reg.open_escalations():
        return False, "an escalation is open; the phase is paused until the user resolves it"
    rnd = round_record(reg, n)
    # Plan 0004 B4 (pyreview Phase B): a failed ask counts too, so forced failures cannot buy uncounted server turns.
    failed = [f["id"] for f in fs.round_attempts(reg.flow, n)]
    if len(rnd["asks"]) + len(failed) >= ROUND_ASK_CAP:
        # Plan 0005 B2 (G3 protocol line P5): the arithmetic, so `asks 4/5` and a cap refusal agree.
        used = f"{len(rnd['asks'])} asks" + (f" + {len(failed)} failed attempt(s) {failed}" if failed else "")
        return False, (f"round {n} holds {used} = {len(rnd['asks']) + len(failed)} of {ROUND_ASK_CAP} (the cap); "
                       "close it and open a new round")
    return True, ""


# --------------------------------------------------------------------------- rounds


def blocking_outstanding(reg: Registry) -> Dict[str, dict]:
    """The outstanding manifests that hold up a new round: all but a round's calibration sample, which is
    non-blocking by design (plan 0003 B2: research continues while the sample witness runs)."""
    return {sha: rec for sha, rec in outstanding(reg).items() if not fs.is_sample(rec["manifest"])}


def unsampled_rounds(reg: Registry, phase: Optional[str] = None) -> List[int]:
    """The CLOSED rounds (of `phase`, or of every phase still OPEN) that no ROUND witness was ever built for: neither a
    sample nor a full build whose witness was not refused. The sample is non-blocking, but it is not optional (pyreview
    Phase B S3): with the EXIT scope reduced to backing, it is the only witness an eval or an exploration grade gets, so
    the next round and the phase's exit wait until the round's witness is at least on its way."""
    out = []
    for key, rnd in reg.flow["rounds"].items():
        if rnd["status"] != fs.ROUND_CLOSED or (phase is not None and rnd["phase"] != phase):
            continue
        if phase is None and fs.phase_closed(reg.flow, rnd["phase"]):
            continue                              # a decision closure accepted the phase as it was
        n = int(key)
        if not _round_builds(reg, n, True) and not _round_builds(reg, n, False):
            out.append(n)
    return out


def _require_sampled(reg: Registry, phase: Optional[str], before: str) -> None:
    missing = unsampled_rounds(reg, phase)
    if missing:
        raise Refused(f"round(s) {missing} closed without a witness; `manifest build --round N` (the round's sample, "
                      f"non-blocking) before {before}")


def round_open(reg: Registry, phase: str, purpose: str, carry: List[str]) -> dict:
    """Open round N. Refused while a round is open, a manifest other than a sample is outstanding (an open remediation
    does not refuse, plan 0003 A11) or a closed round still has no witness build; carried leads must exist and still be
    open work (OPEN or DEFERRED)."""
    if not phase or not purpose.strip():
        raise Usage("a round needs --phase and --purpose")
    if not PHASE_RE.fullmatch(phase):      # pyreview 0006 A THREAT-5: the phase prints raw on every brief header
        raise Usage(f"--phase {phase!r} is not a phase label (letters, digits, . _ - up to 16 characters: 3A, 3B, 4)")
    _require_phase_open(reg, phase)
    if reg.flow.get("open_round") is not None:
        raise Refused(f"round {reg.flow['open_round']} is open; close it first")
    if busy := blocking_outstanding(reg):
        raise Refused(f"{len(busy)} manifest(s) are outstanding; ingest their verdicts first")
    _require_sampled(reg, None, "a new round opens")
    for lid in carry:
        ld = reg.get_lead(lid)
        if _lead_kind(ld) not in (LeadDisposition.OPEN, LeadDisposition.DEFERRED):
            raise Refused(f"{lid} is {_lead_kind(ld)}; only OPEN or DEFERRED leads are carried into a round")
    rid = fs.next_id(reg.flow, "R")
    n = int(rid[1:])
    reg.flow["rounds"][str(n)] = {"n": n, "phase": phase, "purpose": purpose, "carry": list(dict.fromkeys(carry)),
                                  "asks": [], "status": fs.ROUND_OPEN, "opened_at": now(), "closed_at": None}
    reg.flow["open_round"] = n
    reg.flow_event("round-open", round=n, phase=phase)
    return reg.flow["rounds"][str(n)]


def round_ask(reg: Registry, answer: str, question: Optional[str], source: dict,
              references: Optional[List[dict]] = None, grounding: Optional[dict] = None,
              probe: Optional[str] = None) -> dict:
    """Register one answer under the open round (Phase E's `evidence.py ask` wraps this); its sentences are split by
    the tool, its citation list and grounding health kept as provenance (plan 0003 C1), its probe tag (plan 0005 B8)
    in its hash. Refused whenever the gate would deny an ask (`asks_allowed`)."""
    ok, why = asks_allowed(reg)
    if not ok:
        raise Refused(why)
    rnd = open_round_record(reg)
    a = reg.add_ask(rnd["n"], rnd["phase"], question, answer, et.split_sentences(answer), source, references, grounding,
                    probe=probe)
    rnd["asks"].append(a["id"])
    reg.flow_event("round-ask", round=rnd["n"], ask=a["id"], probe=probe)
    return a


def round_eval(reg: Registry, aid: str, record: dict, unlock: bool = False) -> dict:
    """Record an ask's bidirectional eval (plan 0003 B1): while the ask's round is open, or while the ask itself is
    FAILED (a witness judged the eval wrong and remediation rewrites it)."""
    a = reg.get_ask(aid)
    rnd = round_record(reg, a["round"])
    if rnd["status"] != fs.ROUND_OPEN and aid not in fs.failed(reg.flow):
        raise Refused(f"{aid} belongs to closed round {rnd['n']}; its eval changes only while the round is open or "
                      "while the ask is FAILED")
    return reg.set_ask_eval(aid, record, unlock)


def coverage(reg: Registry, rnd: dict) -> Dict[str, dict]:
    """Per-ask sentence coverage of a round, informational only since plan 0003 B1 (D1: the actor registers claims
    for what it will use, so a sentence without a claim is no problem). A registry from before B shows its skips."""
    per_ask: Dict[str, dict] = {}
    for aid in rnd["asks"]:
        a = reg.get_ask(aid)
        all_n = set(range(1, len(a["sentences"]) + 1))
        covered = reg.covered_sentences(aid)
        skipped = {int(k) for k in a.get("skips") or {}}
        per_ask[aid] = {"sentences": len(all_n), "covered": sorted(covered & all_n), "skipped": sorted(skipped),
                        "without_claim": sorted(all_n - covered - skipped), "eval": a.get("eval")}
    return per_ask


def close_problems(reg: Registry, rnd: dict) -> List[str]:
    """Everything that keeps a round from closing: an ask with no recorded eval, a claim citing a sentence the ask
    does not have or an ask outside the round, and the lead problems (fan-out)."""
    problems: List[str] = []
    for aid in rnd["asks"]:
        a = reg.get_ask(aid)
        if not a.get("eval"):
            problems.append(f"{aid} has no recorded eval ({fs.EVAL_USAGE.format(aid=aid)})")
        beyond = sorted(reg.covered_sentences(aid) - set(range(1, len(a["sentences"]) + 1)))
        if beyond:
            problems.append(f"{aid} has {len(a['sentences'])} sentences; claims cite {beyond}")
    return problems + _origin_problems(reg, rnd) + lead_problems(reg, rnd)


def _origin_problems(reg: Registry, rnd: dict) -> List[str]:
    """Claims of the round whose origin names an ask outside it, or an ask but no sentences."""
    problems = []
    for cid, c in sorted(reg.claims.items()):
        origin = c.get("origin") or {}
        if c.get("round") != rnd["n"] or c.get("status") != STATUS_ACTIVE or not origin.get("ask"):
            continue
        if origin["ask"] not in rnd["asks"]:
            problems.append(f"{cid} cites ask {origin['ask']}, which is not an ask of round {rnd['n']}")
        elif not origin.get("sentences"):
            problems.append(f"{cid} names ask {origin['ask']} but no sentences")
    return problems


def disposed_in_round(ld: dict, rnd: dict) -> bool:
    """The lead's latest `lead-dispose` was written while this round was open (plan 0006 F1, G5 E-6): a carried lead
    keeps its earlier disposition until the round disposes it again, and a DEFERRED written in this round (to a later
    one) is a disposition of this round. The timestamps come from `now()` (ISO 8601 UTC), so they compare as text; a
    closed round's window ends at `closed_at`."""
    opened, closed = str(rnd.get("opened_at") or ""), str(rnd.get("closed_at") or "")
    for entry in reversed(ld.get("history") or []):
        if entry.get("op") == "lead-dispose":
            at = str(entry.get("at") or "")
            return bool(opened) and at >= opened and (not closed or at <= closed)
    return False


def lead_problems(reg: Registry, rnd: dict) -> List[str]:
    """A round's leads (created in it or carried into it) are disposed, and no lead still DEFERRED to
    this round or an earlier one remains: a DEFERRED lead blocks its round until it is CHASED. A carried DEFERRED
    lead the round disposed again (DEFERRED to a later round included) is disposed (plan 0006 F1: G5 round 2 could
    never close while J28 and J36 re-deferred L10, L20-L22 and `round show` kept calling them undisposed)."""
    n = rnd["n"]
    carry = set(rnd.get("carry", []))
    problems = []
    for lid, ld in sorted(reg.leads.items(), key=lambda kv: id_order(kv[0])):
        if ld.get("status") == STATUS_RETIRED:
            continue                 # a retired lead's successor carries its work (plan 0003 A12; found by the C lint tests)
        kind = _lead_kind(ld)
        carried = lid in carry
        deferred_to = int((ld.get("disposition") or {}).get("round") or 0)
        if (ld.get("round") == n or carried) and kind == LeadDisposition.OPEN:
            problems.append(f"{lid} is OPEN")
        elif carried and kind == LeadDisposition.DEFERRED and not disposed_in_round(ld, rnd):
            problems.append(f"{lid} was carried into round {n} and keeps its earlier DEFERRED; chase it or dispose it "
                            "again (DEFERRED to a later round counts)")
        elif kind == LeadDisposition.DEFERRED and deferred_to <= n:
            problems.append(f"{lid} is DEFERRED to round {deferred_to}; carry it and chase it before round {n} closes")
    return problems


def round_close(reg: Registry) -> dict:
    """Close the open round once every ask carries its recorded eval and every lead is disposed (plan 0003 B1:
    sentence coverage and skips are gone; the eval is the methodology's own per-answer duty). A round with neither an
    ask nor an active claim of its own is refused (plan 0004 B5)."""
    rnd = open_round_record(reg)
    # Plan 0004 B5 (G2 R8 row 11): a chase round may register corpus claims for a frozen thread and ask nothing; G2's
    # round 4 had to ask A7 only so it could close. A round with neither an ask nor a claim of its own stays refused.
    if not rnd["asks"] and not any(c.get("round") == rnd["n"] and c.get("status") == STATUS_ACTIVE
                                   for c in reg.claims.values()):
        raise Refused(f"round {rnd['n']} holds no ask and no claim; register its answers (`ask`) or its claims "
                      "(`claim add --round N`) before closing it")
    problems = close_problems(reg, rnd)
    if problems:
        raise Refused(f"round {rnd['n']} cannot close ({len(problems)} problem(s)): " + "; ".join(problems))
    rnd["status"] = fs.ROUND_CLOSED
    rnd["closed_at"] = now()
    reg.flow["open_round"] = None
    reg.flow_event("round-close", round=rnd["n"], asks=list(rnd["asks"]))
    return rnd


# --------------------------------------------------------------------------- scopes and manifests


def _claim_phase(c: dict) -> Optional[str]:
    return (c.get("origin") or {}).get("phase")


def _cites(f: dict, claim_ids: Set[str]) -> bool:
    return bool((set(f.get("supports", [])) | set(f.get("against", []))) & claim_ids)


def _members(reg: Registry, rounds: Set[int], phase: Optional[str] = None) -> Dict[str, Set[str]]:
    """The items of a set of rounds (and, for a phase, every item whose origin names it): claims, asks,
    leads created in or carried into those rounds, and the findings citing any of the claims."""
    recs = [r for k, r in reg.flow["rounds"].items() if int(k) in rounds]
    claims = {cid for cid, c in reg.claims.items()
              if c.get("round") in rounds or (phase is not None and _claim_phase(c) == phase)}
    carried = {lid for r in recs for lid in r.get("carry", [])}
    if phase is None:
        asks = {aid for r in recs for aid in r["asks"]}
    else:
        asks = {aid for aid, a in reg.asks.items() if a.get("phase") == phase}
    return {"claims": claims, "asks": asks,
            "leads": {lid for lid, ld in reg.leads.items() if ld.get("round") in rounds or lid in carried},
            "findings": {fid for fid, f in reg.findings.items() if _cites(f, claims)}}


def phase_rounds(reg: Registry, phase: str) -> Set[int]:
    """The round numbers that belong to a phase."""
    return {int(k) for k, r in reg.flow["rounds"].items() if r["phase"] == phase}


def phase_members(reg: Registry, phase: str) -> Dict[str, Set[str]]:
    """Every item of a phase, by scope key (the exit scope before locks are removed)."""
    return _members(reg, phase_rounds(reg, phase), phase)


def round_members(reg: Registry, n: int) -> Dict[str, Set[str]]:
    """Every item of one round, by scope key."""
    return _members(reg, {n})


def member_counts(reg: Registry, members: Dict[str, Set[str]]) -> Tuple[int, int]:
    """(active claims, findings and leads among `members`, how many of them are locked)."""
    items = (reg.find_item(iid)[1] for key in ("claims", "findings", "leads") for iid in members.get(key, set()))
    active = [it for it in items if it is not None and it.get("status") == STATUS_ACTIVE]
    return len(active), sum(1 for it in active if is_locked(it))


def _predecessors(item: dict) -> Set[str]:
    return set((item.get("lineage") or {}).get("predecessors") or [])


LINEAGE_KINDS = ("claim", "lead", "finding")


def lineage_preds(reg: Registry) -> Dict[str, Set[str]]:
    """{item id: its lineage predecessors} over claims, leads and findings. A finding's link may live on either side
    (plan 0004 A3): `finding add --successor-of` records it on the successor, `finding retire --successor` on the retired
    finding (`retired.successors`), so a locked successor's hash never moves."""
    preds: Dict[str, Set[str]] = {}
    for kind in LINEAGE_KINDS:
        for iid, item in reg.item_map(kind).items():
            p = _predecessors(item)
            if p:
                preds.setdefault(iid, set()).update(p)
            if kind == "finding":
                for s in (item.get("retired") or {}).get("successors") or []:
                    preds.setdefault(s, set()).add(iid)
    return preds


def _reverse(preds: Dict[str, Set[str]]) -> Dict[str, List[str]]:
    rev: Dict[str, List[str]] = {}
    for iid, ps in preds.items():
        for p in ps:
            rev.setdefault(p, []).append(iid)
    return rev


def successors(reg: Registry, ids: Iterable[str]) -> Set[str]:
    """Every claim, lead or finding descending from ids through lineage predecessors (a split's parts, a successor-of,
    a lead or finding retired for a successor)."""
    rev = _reverse(lineage_preds(reg))
    out: Set[str] = set()
    frontier = set(ids)
    while frontier:
        nxt = {s for x in frontier for s in rev.get(x, ()) if s not in out}
        out |= nxt
        frontier = nxt
    return out


def ancestors(reg: Registry, iid: str) -> List[str]:
    """The lineage chain above an item, nearest first (plan 0003 A8, A12): every declared predecessor, transitively."""
    preds = lineage_preds(reg)
    out: List[str] = []
    frontier = [iid]
    while frontier:
        nxt: List[str] = []
        for anc in frontier:
            for p in sorted(preds.get(anc, ()), key=id_order):
                if p not in out and p != iid:
                    out.append(p)
                    nxt.append(p)
        frontier = nxt
    return out


def prior_passes(reg: Registry, iid: str, key: Optional[Tuple[str, Optional[str]]] = None) -> List[str]:
    """The ingested verdicts that PASSed item iid at its CURRENT content hash and grade (plan 0003 D2): a later FAIL
    at the same key contradicts them. `key` is the (content_hash, grade) the caller already computed (ingest records it
    on the outcome), so one key is used on both paths. Verdict outcomes written before plan 0003 carry no content hash
    and never match."""
    kind, item = reg.find_item(iid)
    if item is None:
        return []
    if key is None:
        key = (reg.content_hash(kind, item), item.get("grade"))
    out = []
    for vid, v in fs.verdicts_in_order(reg.flow):
        o = v["outcomes"].get(iid) or {}
        if o.get("outcome") in PASSING and o.get("content_hash") and (o.get("content_hash"), o.get("grade")) == key:
            out.append(vid)
    return out


def contested_live(reg: Registry) -> Dict[str, dict]:
    """The CONTESTED items still awaiting a tiebreak: active and unchanged since the contesting FAIL. An item the
    actor edited or retired since is moot (it re-enters the normal scopes); `build_tiebreak` drops it from the record."""
    out = {}
    for iid, rec in fs.contested(reg.flow).items():
        _, item = reg.find_item(iid)
        if item is not None and item.get("status") == STATUS_ACTIVE and item["hash"] == rec.get("hash"):
            out[iid] = rec
    return out


def _unlocked(reg: Registry, members: Dict[str, Set[str]], exclude: Set[str]) -> Scope:
    """Members that are active, not locked-and-unchanged and not excluded, as {key: {id: hash}}. A RETIRED item
    never enters a scope of any role (plan 0003 A5): it is immutable, a witness has nothing to grade on it, and
    its successors are the scope."""
    scope: Scope = {}
    for kind, key in SCOPE_KEYS:
        items = reg.item_map(kind)
        scope[key] = {iid: items[iid]["hash"] for iid in sorted(members.get(key, set()), key=id_order)
                      if iid in items and items[iid].get("status") != STATUS_RETIRED and not is_locked(items[iid])
                      and iid not in exclude}
    return scope


def pending_claims(reg: Registry, ids: Iterable[str]) -> List[str]:
    """The active claims among ids still graded PENDING: no witness can judge an ungraded claim (plan 0003 A4)."""
    return sorted((iid for iid in ids if iid in reg.claims and reg.claims[iid].get("status") == STATUS_ACTIVE
                   and reg.claims[iid].get("grade") == Grade.PENDING), key=id_order)


def _locked_context(reg: Registry, scope_ids: Set[str], extra: Iterable[str] = ()) -> Dict[str, str]:
    """Items the scoped ones rest on but which are not themselves judged: premises, predecessors, a
    finding's supports and againsts, a BOUNDARY lead's absence claim, and `extra` (an EXIT manifest's thread
    backing, T-0002-f-11). Shown to the witness, never graded."""
    refs: Set[str] = set(extra)
    for iid in scope_ids:
        kind, item = reg.find_item(iid)
        if kind == "claim":
            refs |= set(item.get("premises") or []) | set((item.get("lineage") or {}).get("predecessors") or [])
        elif kind == "finding":
            refs |= set(item.get("supports", [])) | set(item.get("against", []))
        elif kind == "lead" and (item.get("disposition") or {}).get("claim"):
            refs.add(item["disposition"]["claim"])
    out = {}
    for r in sorted(refs - scope_ids, key=id_order):
        _, item = reg.find_item(r)
        if item is not None:
            out[r] = item["hash"]
    return out


def _shards(scope: Scope) -> List[Scope]:
    flat = [(key, iid, h) for _, key in SCOPE_KEYS for iid, h in scope.get(key, {}).items()]
    if not flat:
        return [fs.empty_scope()]
    out = []
    for i in range(0, len(flat), SHARD_SIZE):
        part: Scope = fs.empty_scope()
        for key, iid, h in flat[i:i + SHARD_SIZE]:
            part[key][iid] = h
        out.append(part)
    return out


def territory_stamp(reg: Registry, phase: Optional[str]) -> Optional[dict]:
    """{version, sha} of a phase's frozen territory, bound into EXIT manifests; None before exit #1."""
    t = fs.territory(reg.flow, phase) if phase else None
    return {"version": t["version"], "sha": t["sha"]} if t else None


@dataclass(frozen=True)
class BuildSpec:
    """What one manifest build is for (pyreview Phase A, T-0003-a-R6): the role, the phase and round it counts
    against, a remediation's `remediates` record, and role fields merged into every shard (a tiebreak's verdicts)."""
    role: Role
    phase: Optional[str]
    round_no: Optional[int] = None
    remediates: Optional[dict] = None
    sample: Optional[dict] = None           # a round's calibration sample record (plan 0003 B2); None for a full build
    extra: Optional[dict] = None


def _manifest(reg: Registry, spec: BuildSpec, scope: Scope, shard: List[int], build: str, cycle: int) -> dict:
    pin = reg.corpus_pin
    role, phase = spec.role, spec.phase
    backing = fs.backing_ids(fs.territory(reg.flow, phase)) if role == Role.EXIT and phase else []
    m = {"schema": MANIFEST_SCHEMA, "notebook": reg.data.get("notebook"), "phase": phase, "role": str(role),
         "round": spec.round_no, "shard": shard, "build": build, "cycle": cycle, "nonce": secrets.token_hex(8),
         "corpus": {"version": pin.get("version"), "manifest_sha256": pin.get("manifest_sha256"),
                    "stable_content_sha": pin.get("stable_content_sha")},
         "scope": scope, "locked_context": _locked_context(reg, fs.scope_ids(scope), backing),
         "rules": [r.value for r in Reason], "remediates": spec.remediates,
         "territory": territory_stamp(reg, phase) if role in (Role.EXIT, Role.CRITIC, Role.COVER) else None,
         "registry_head": reg.data.get("head"), **(spec.extra or {})}
    if spec.sample is not None:
        m["sample"] = spec.sample
    m["sha"] = canonical_hash(m)
    return m


def _round_builds(reg: Registry, n: int, sample: bool) -> List[dict]:
    """Round n's ROUND manifest records (samples or full builds) that a witness may judge or has judged: not VOID, and
    not judged by a refused witness (one that stopped early or answered prose judged nothing, so it neither spends the
    round's sample nor makes the next full build a residue build; pyreview Phase B C4, the actor's reading)."""
    return [rec for rec in fs.round_builds(reg.flow, n) if fs.is_sample(rec["manifest"]) == sample
            and not (reg.flow["verdicts"].get(rec.get("verdict") or "") or {}).get("refused")]


def _cycle_number(reg: Registry, spec: BuildSpec) -> int:
    """Which in-round cycle a build is (plan 0003 A9): 0 for any build with no round (the exit-FAIL ceiling bounds
    that loop); otherwise one more than the round has taken. Every REMEDIATION and TIEBREAK build counts. A ROUND build
    is first-pass judging, cycle 0, when it is the round's sample or its first full build (user decision 2026-10-29: "First
    sample + first full = 0"); a later full build is a residue build and counts. A voided build cost no witness."""
    if spec.round_no is None or spec.role not in CYCLE_ROLES | {Role.ROUND}:
        return 0
    if spec.role == Role.ROUND and (spec.sample is not None or not _round_builds(reg, spec.round_no, False)):
        return 0
    return fs.round_cycles(reg.flow, spec.round_no) + 1


def _refuse_pending(reg: Registry, ids: Iterable[str]) -> None:
    pending = pending_claims(reg, ids)
    if pending:
        raise Refused(f"{pending} are graded PENDING (a premise moved, an absence record was re-run, or the claim was "
                      "never graded); grade or retire them before witnessing. No witness judges an ungraded claim")


def use_exempt(reg: Registry) -> Set[str]:
    """The items the closed-phase guard lets through: the point of use and every lineage successor of it (D1: a
    finding made after 3A closed still has its 3A supports judged, and a FAILed support's split parts remediate)."""
    use = set(uz.point_of_use(reg))
    return use | successors(reg, use)


def _refuse_unbuildable(reg: Registry, role: Role, ids: Set[str]) -> None:
    """The four reasons no manifest is built over `ids` (T-0003-a-R4): an empty scope (only an EXIT or CRITIC
    witness judges territory or completeness with none), a PENDING-graded claim (plan 0003 A4: the list is printed;
    grade or retire before witnessing), an item of a CLOSED phase, and an item already in an outstanding manifest."""
    if not ids and role not in (Role.EXIT, Role.CRITIC):
        raise Refused("nothing to witness: every item in that scope is locked and unchanged")
    _refuse_pending(reg, ids)
    # An item whose every phase is CLOSED (a finding citing an open phase's claims too still belongs to that open
    # phase) never enters a scope of any role: the item's phase must be reopened first (an unlock does that). The
    # point of use is the exception outside a ROUND (plan 0003 B3): it is judged where the deliverable uses it,
    # whatever its phase; a round's own scope never holds another phase's claims, so a ROUND build gets no exemption.
    # A lead carried into an open round belongs to that round's phase (`phases_of`, plan 0006 H1), so it passes here.
    closed = [iid for iid in ids
              if reg.phases_of([iid]) and all(fs.phase_closed(reg.flow, p) for p in reg.phases_of([iid]))]
    if role in (Role.COVER, Role.FINDINGS):
        closed = []        # plan 0006 K (G7 pause 4, K-10): a COVER or FINDINGS scope reads every phase's claims (as
        #                    backing candidates, as supports); the worker judges and locks nothing, and what it writes is
        #                    judged at the exit or by the FINDING witness
    elif closed and role != Role.ROUND:
        closed = list(set(closed) - use_exempt(reg))
    closed = sorted(closed, key=id_order)
    if closed:
        raise Refused(f"{closed} belong to CLOSED phase(s); a closed phase takes no manifest of any role (an unlock on "
                      "one of its items reopens it; a lead carried into an open round belongs to that round's phase)")
    busy = {iid: sha for sha, rec in outstanding(reg).items() for iid in _scoped_ids(rec["manifest"])}
    clash = sorted(ids & set(busy), key=id_order)
    if clash:
        raise Refused(f"{clash} are already in outstanding manifest(s) {sorted({busy[i][:12] for i in clash})}; "
                      "ingest those verdicts first")


def _record_cycle(reg: Registry, spec: BuildSpec, cycle: int, build: str, built: List[dict], items: int) -> None:
    """A build that is an in-round cycle (plan 0003 A9) moves its round's counter and joins its cycle record."""
    if not cycle:
        return
    rnd = round_record(reg, spec.round_no)
    rnd["cycles"] = cycle
    rnd.setdefault("cycle_builds", []).append({"cycle": cycle, "build": build, "role": str(spec.role), "at": now(),
                                               "manifests": [m["sha"][:12] for m in built], "items": items})


def _commit_manifests(reg: Registry, spec: BuildSpec, parts: List[Scope], extras: Optional[List[dict]] = None,
                      **event: object) -> List[dict]:
    """Record one OUTSTANDING manifest per shard in `parts` (the caller shards: `_shards` for a flat scope, one part
    for a sample, `_components` for findings), all stamped with one build id and the in-round cycle number it counts
    as (`_refuse_unbuildable` says when nothing is built). `extras` (plan 0006: an ASK build's per-shard `job`
    record) gives each shard its own `extra` in place of the spec's; `event` adds fields to the build event."""
    ids = {iid for part in parts for iid in fs.scope_ids(part)}
    _refuse_unbuildable(reg, spec.role, ids)
    build = secrets.token_hex(6)
    cycle = _cycle_number(reg, spec)
    built = []
    per_part = extras if extras is not None else [spec.extra] * len(parts)
    for k, (part, extra) in enumerate(zip(parts, per_part), 1):
        m = _manifest(reg, replace(spec, extra=extra), part, [k, len(parts)], build, cycle)
        reg.flow["manifests"][m["sha"]] = {"manifest": m, "status": OUTSTANDING, "verdict": None, "built_at": now()}
        built.append(m)
    _record_cycle(reg, spec, cycle, build, built, len(ids))
    reg.flow_event("manifest-build", role=str(spec.role), manifests=[m["sha"] for m in built], items=len(ids),
                   cycle=cycle, **event)
    return built


def round_candidates(reg: Registry, n: int) -> Scope:
    """What a ROUND witness of round n may judge: the round's claims, asks, leads and the findings citing its claims,
    minus locked unchanged items, items under remediation (the FAIL set and its successors) and CONTESTED items (a
    tiebreak judges them). An open remediation does not refuse (plan 0003 A11): its items are excluded by id."""
    failed = set(fs.failed(reg.flow))
    return _unlocked(reg, _members(reg, {n}), failed | successors(reg, failed) | set(contested_live(reg)))


def sample_seed(reg: Registry, n: int) -> str:
    """The seed a round's sample is drawn with: the notebook, the round and its open time, nothing the actor moves by
    editing the registry (pyreview Phase B S5: the head would let a void-and-rebuild reroll the draw)."""
    rnd = round_record(reg, n)
    return canonical_hash({"notebook": reg.data.get("notebook"), "round": n, "opened_at": rnd.get("opened_at")})


def build_round(reg: Registry, n: int, sample: bool = True) -> List[dict]:
    """Round N's witness over `round_candidates`; the round must be closed. By default (plan 0003 B2) one calibration
    sample shard of at most SAMPLE_SIZE items (evidence_sample), once per round, before any full build, and
    non-blocking; `sample=False` (`--full`) scopes every candidate in shards, and a later full build is the round's
    residue build (a cycle, A9)."""
    rnd = round_record(reg, n)
    _require_phase_open(reg, rnd["phase"])
    if rnd["status"] != fs.ROUND_CLOSED:
        raise Refused(f"round {n} is open; close it (an eval per ask, every lead disposed) before building its manifest")
    scope = round_candidates(reg, n)
    spec = BuildSpec(Role.ROUND, rnd["phase"], n)
    if not sample:
        return _commit_manifests(reg, spec, _shards(scope))
    prior = _round_builds(reg, n, True)
    if prior:
        raise Refused(f"round {n} already has its sample (manifest {prior[0]['manifest']['sha'][:12]}, "
                      f"{prior[0]['status']}); `manifest build --round {n} --full` judges the rest")
    if _round_builds(reg, n, False):          # pyreview Phase B C2: a sample after a full build would be an uncounted residue
        raise Refused(f"round {n} already had a full build; `manifest build --round {n} --full` judges the rest")
    _refuse_pending(reg, fs.scope_ids(scope))                   # the sample is drawn from a graded pool
    part, record = sm.select(reg, scope, sample_seed(reg, n), sm.prefer(reg))
    return _commit_manifests(reg, replace(spec, sample=record), [part])


def _components(reg: Registry, fids: List[str]) -> List[Scope]:
    """FINDING scopes grouped so a finding never sits in another shard than an unlocked item it rests on: findings
    sharing a support join one component; components are packed into shards of about SHARD_SIZE items (a larger
    component is one shard of its own)."""
    groups: List[Set[str]] = []
    for fid in fids:
        ids = fs.scope_ids(_unlocked(reg, uz.ids_by_key(reg, uz.finding_use(reg, fid)), set()))
        joined = [g for g in groups if g & ids]
        for g in joined:
            groups.remove(g)
            ids |= g
        if ids:
            groups.append(ids)
    shards: List[Set[str]] = []
    for g in sorted(groups, key=lambda g: min(id_order(i) for i in g)):
        if shards and len(shards[-1]) + len(g) <= SHARD_SIZE:
            shards[-1] |= g
        else:
            shards.append(set(g))
    return [_unlocked(reg, uz.ids_by_key(reg, ids), set()) for ids in shards]


def build_finding(reg: Registry, fid: Optional[str]) -> List[dict]:
    """FINDING manifest(s) (plan 0003 B3): a finding (or, with fid None, every active finding) with its unlocked
    supports, againsts and their premises, the finding and what it rests on in one shard. Needs quiet (no open
    round, remediation, CONTESTED item or outstanding manifest). A finding whose support FAILs stays unlocked
    (ingest holds its PASS) and the remediation brief names it."""
    _require_quiet(reg, "manifest build --finding")
    if fid is not None:
        f = reg.get_finding(fid)
        if f.get("status") != STATUS_ACTIVE:
            raise Refused(f"finding {fid} is {f.get('status')}; retired items are never witnessed")
        fids = [fid]
    else:
        fids = sorted((k for k, f in reg.findings.items() if f.get("status") == STATUS_ACTIVE), key=id_order)
        if not fids:
            raise Refused("no active finding to witness")
    return _commit_manifests(reg, BuildSpec(Role.FINDING, None), _components(reg, fids))


def settle_retired(reg: Registry) -> List[str]:
    """A FAIL-set item that is now RETIRED is satisfied by its retirement once every active successor is locked
    (or it has none), plan 0003 A5: it leaves the FAIL set into `remediation.retired`, and an emptied remediation
    closes. Called before a remediation build and after every ingest; the caller's flow event binds the change."""
    rem = reg.flow.get("remediation")
    if not rem:
        return []
    retired = [(iid, f, reg.find_item(iid)[1]) for iid, f in list(rem["failed"].items())
               if (reg.find_item(iid)[1] or {}).get("status") == STATUS_RETIRED]
    if not retired:
        return []
    # One reverse lineage index for the whole pass (pyreview Phase A, P15-R12): predecessor -> direct successors; findings
    # included (plan 0004 A3: a retired FAILed finding settles once its successor locks).
    rev = _reverse(lineage_preds(reg))

    def descendants(iid: str) -> Iterable[dict]:
        seen, frontier = set(), [iid]
        while frontier:
            nxt = [s for x in frontier for s in rev.get(x, []) if s not in seen]
            seen.update(nxt)
            frontier = nxt
            for s in nxt:
                yield reg.find_item(s)[1]
    settled = []
    for iid, f, item in retired:
        if any(d is not None and d.get("status") == STATUS_ACTIVE and not is_locked(d) for d in descendants(iid)):
            continue
        rem.setdefault("retired", {})[iid] = dict(f, retired_at=(item.get("retired") or {}).get("at"), settled_at=now())
        settled.append(iid)
    fs.drop_failed(reg.flow, settled)
    return settled


def _by_verdict_round(reg: Registry, items: Dict[str, dict]) -> List[Tuple[Tuple[Optional[str], Optional[int]], List[str]]]:
    """Items grouped by the (phase, round) of the verdict that FAILed or contested them, in (phase, round) order, so
    each build counts against the round it belongs to."""
    groups: DefaultDict[Tuple[Optional[str], Optional[int]], List[str]] = defaultdict(list)
    for iid, rec in items.items():
        v = reg.flow["verdicts"].get(rec["verdict"]) or {}
        groups[(v.get("phase"), v.get("round"))].append(iid)
    return sorted(groups.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0))


def build_remediation(reg: Registry, vid: Optional[str], contest: List[str]) -> List[dict]:
    """A REMEDIATION manifest set: the FAILED items (of verdict vid, or of every verdict when vid is None: plan 0003
    A10) that are still FAILED, plus their lineage successors, and nothing else, one build per (phase, round) of the
    failing verdicts. A FAILED item that was retired is settled or scoped through its successors (`remediates.retired`);
    a FAILED item left unchanged is refused unless contested by id. Returns [] when settling closed the remediation."""
    rem = reg.flow.get("remediation")
    if not rem:
        raise Refused("no remediation is open")
    if vid is not None and vid not in rem.get("verdicts", []):
        raise Refused(f"{vid} opened no remediation that is still open")
    settled = settle_retired(reg)
    rem = reg.flow.get("remediation")
    if not rem:
        reg.flow_event("remediation-close", settled=settled,
                       reason="every FAILED item was retired and its successors are locked")
        return []
    failed = {iid: f for iid, f in rem["failed"].items() if vid is None or f["verdict"] == vid}
    if not failed:
        raise Refused(f"every item {vid} failed has since passed or was settled")
    unknown = sorted(set(contest) - set(failed), key=id_order)
    if unknown:
        raise Usage(f"--contest {unknown}: not among the FAILED items {sorted(failed, key=id_order)}")
    retired = {iid for iid in failed if (reg.find_item(iid)[1] or {}).get("status") == STATUS_RETIRED}
    unchanged = sorted((iid for iid, f in failed.items() if iid not in retired and reg.find_item(iid)[1]["hash"] == f["hash"]
                        and iid not in contest), key=id_order)
    if unchanged:
        raise Refused(f"{unchanged} are unchanged since they failed; remediate them (regrade, split, retire, re-dispose) "
                      "or pass --contest ID to put the same content before a fresh witness")
    built: List[dict] = []
    for (phase, round_no), group in _by_verdict_round(reg, failed):
        if phase is not None and fs.phase_closed(reg.flow, phase):
            # The failing verdict's phase has since closed (a cross-phase backing claim FAILed by its exit, then a decision
            # closure of that phase; pyreview Phase B C1): the items are still at the point of use, so they are judged under
            # no phase, as a FINDING verdict is, instead of a stamp that ingest would refuse.
            phase = None
        members: Dict[str, Set[str]] = {key: set() for _, key in SCOPE_KEYS}
        for iid in group + sorted(successors(reg, group), key=id_order):
            kind, _ = reg.find_item(iid)
            members[fs.SCOPE_KEY_OF[kind]].add(iid)
        scope = _unlocked(reg, members, set())
        verdicts = sorted({failed[i]["verdict"] for i in group}, key=id_order)
        remediates = {"verdicts": verdicts, "verdict": vid,
                      "manifests": [reg.flow["verdicts"][x]["manifest"] for x in verdicts],
                      "failed": sorted((i for i in group if i not in retired), key=id_order),
                      "retired": sorted((i for i in group if i in retired), key=id_order), "settled": settled}
        built += _commit_manifests(reg, BuildSpec(Role.REMEDIATION, phase, round_no, remediates=remediates), _shards(scope))
    return built


def build_tiebreak(reg: Registry) -> List[dict]:
    """A TIEBREAK manifest set over every CONTESTED item (plan 0003 D2): a FAIL that contradicted a prior PASS at the
    same content and grade, batched, one build per (phase, round) of the contesting verdicts. The manifest names both
    prior verdicts per item; the tiebreak verdict is final (PASS locks, FAIL opens remediation). A contested item the
    actor has since edited or retired is moot and leaves the record."""
    all_contested = fs.contested(reg.flow)
    if not all_contested:
        raise Refused("no CONTESTED item awaits a tiebreak")
    live = contested_live(reg)
    moot = sorted(set(all_contested) - set(live), key=id_order)
    if not live:
        raise Refused(f"every CONTESTED item ({moot}) was edited or retired since; they re-enter the normal scopes")
    for iid in moot:                     # bound into the chain by the manifest-build event below
        del reg.flow["contested"][iid]
    built: List[dict] = []
    for (phase, round_no), group in _by_verdict_round(reg, live):
        scope = fs.empty_scope()
        for iid in sorted(group, key=id_order):
            kind, item = reg.find_item(iid)
            scope[fs.SCOPE_KEY_OF[kind]][iid] = item["hash"]
        extra = {"tiebreak": {iid: {"passed": live[iid].get("prior"), "failed": live[iid]["verdict"]} for iid in group}}
        built += _commit_manifests(reg, BuildSpec(Role.TIEBREAK, phase, round_no, extra=extra), _shards(scope))
    return built


# --------------------------------------------------------------------------- worker jobs (plan 0006)


def _ask_job_problem(reg: Registry, aid: str, a: dict, rejects: Optional[str] = None) -> Optional[str]:
    """Why no ASK job is built over this ask (plan 0006 A2), or None: retired, already evaluated (then it is a REMEDIATE
    matter; a `--rejects` claims-only rebuild expects the eval), in a closed round and not FAILED. The outstanding
    clash, the closed phase and the empty scope are `_refuse_unbuildable`'s."""
    if a.get("status") != STATUS_ACTIVE:
        return f"ask {aid} is {a.get('status')}; retired items are never worked"
    if a.get("eval") and rejects is None:
        who = (a["eval"].get("by") or "the actor")
        return (f"{aid} already carries an eval (recorded by {who}); an eval is rewritten only by a REMEDIATE job after "
                f"a witness FAILed it, never by a second ASK job (`--ask-job {aid} --rejects J<k>` rebuilds the claim "
                "rows a job rejected)")
    rnd = round_record(reg, a["round"])
    if rnd["status"] != fs.ROUND_OPEN and aid not in fs.failed(reg.flow):
        return (f"{aid} belongs to closed round {rnd['n']} and is not FAILED; an ASK job runs while the ask's round is "
                "open (or while the ask is FAILED)")
    return None


def _ask_job_part(doc: dict, i: int, lo: int, hi: int) -> dict:
    """The `job` record of shard i of an ASK build: the stage sliced to specs lo..hi-1 (each keeping its 1-based index
    in the whole stage, so a worker's `spec` numbers mean the same on every shard); `specs` is `[0, 0]` for a stage with
    no spec at all."""
    section = fs.SECTION_EVAL_CLAIMS if i == 0 else fs.SECTION_CLAIMS
    specs = doc.get("claims") or []
    return {"ask": doc["ask"], "section": section, "specs": [lo + 1, hi] if hi > lo else [0, 0],
            "stage": dict(doc, claims=[dict(s, index=lo + j + 1) for j, s in enumerate(specs[lo:hi])])}


def _ask_job_parts(doc: dict) -> List[dict]:
    """The `job` record of every shard of one ASK build: the first carries the EVAL section and the first CLAIMS_SHARD
    specs, each later one a CLAIMS-only slice of the stage (plan 0006 A2)."""
    n = len(doc.get("claims") or [])
    bounds = [(k, min(k + CLAIMS_SHARD, n)) for k in range(0, n, CLAIMS_SHARD)] or [(0, 0)]
    return [_ask_job_part(doc, i, lo, hi) for i, (lo, hi) in enumerate(bounds)]


REJECTS_CHAIN_MAX = 3      # `--rejects` rebuilds in one chain (J1 -> J5 rebuilds J1 -> J9 rebuilds J5) before the dead end is a STEER


def _job_stage(reg: Registry, j: dict) -> dict:
    m = (reg.flow["manifests"].get(str(j.get("manifest"))) or {}).get("manifest") or {}
    return (m.get("job") or {}).get("stage") or {}


def _settled_spec_keys(reg: Registry, aid: str) -> set:
    """The spec keys (`_spec_key`) on this ask that need no row: carried by an active claim, or pruned by a worker job
    (a prune is the worker's decision and is never re-offered)."""
    have = set()
    for c in reg.claims.values():
        origin = c.get("origin") or {}
        if c.get("status") == STATUS_ACTIVE and origin.get("ask") == aid:
            have.add(_spec_key(origin.get("sentences"), c.get("attributed_sid"), [s.get("find") for s in c.get("segments") or []]))
    for _, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.ASK or j.get("item") != aid:
            continue
        pruned = set(((j.get("applied") or {}).get(fs.SECTION_CLAIMS) or {}).get("pruned") or [])
        for s in _job_stage(reg, j).get("claims") or []:
            if s.get("index") in pruned:
                have.add(_spec_key(s.get("sentences"), s.get("sid"), s.get("find")))
    return have


def owed_specs(reg: Registry, aid: str, jid: str) -> Dict[int, str]:
    """{stage spec index: why a row is still owed} for ASK job `jid` on `aid`, or {} (plan 0006 J): the claim rows it
    rejected that name a spec of its stage (A-6: a row naming a spec outside the stage is not rebuildable, the build
    refused it forever), the specs it addressed with neither a row nor a prune (A-6's second half; G6 J23: a rejected
    prune left spec 16 unaddressed and nothing re-offered it), and for a procedurally REFUSED job every spec of its stage
    (A-2: a REFUSED claims shard lost up to CLAIMS_SHARD specs in silence). A spec an active claim of the ask carries, or
    a worker pruned, is settled and dropped (A-5: the stale offer over a committed spec). An eval-only job owes nothing."""
    j = fs.jobs(reg.flow).get(jid)
    if j is None or j.get("role") != Role.ASK or j.get("item") != aid or j.get("superseded_by"):
        return {}          # plan 0006 K (G7 pause 3): a re-read job's stage belongs to its superseder; it owes nothing
    stage = _job_stage(reg, j)
    specs = {s["index"]: s for s in stage.get("claims") or [] if isinstance(s.get("index"), int)}
    if not specs:
        return {}
    owed: Dict[int, str] = {}
    if j.get("refused"):
        owed = {idx: f"{jid} was REFUSED ({j['refused']}); no row of its stage applied" for idx in specs}
    else:
        for r in j.get("rejected") or []:
            if r.get("section") == fs.SECTION_CLAIMS and "row" in r and r.get("spec") in specs:
                owed[r["spec"]] = str(r.get("problem"))
        for idx in ((j.get("applied") or {}).get(fs.SECTION_CLAIMS) or {}).get("unaddressed") or []:
            if idx in specs:
                owed.setdefault(idx, "the job gave neither a row nor a prune for this spec")
    settled = _settled_spec_keys(reg, aid)
    return {idx: why for idx, why in sorted(owed.items())
            if _spec_key(specs[idx].get("sentences"), specs[idx].get("sid"), specs[idx].get("find")) not in settled}


def rebuild_chain(reg: Registry, jid: str) -> List[str]:
    """`jid` and the jobs it rebuilt, back to the root: a `--rejects` rebuild's manifest names the job it rebuilds."""
    chain = [jid]
    while True:
        j = fs.jobs(reg.flow).get(chain[-1]) or {}
        m = (reg.flow["manifests"].get(str(j.get("manifest"))) or {}).get("manifest") or {}
        prev = str(((m.get("job") or {}).get("rejects")) or "")
        if not prev or prev in chain:
            return chain
        chain.append(prev)


def rebuilt_jobs(reg: Registry) -> set:
    """The job ids some manifest (outstanding or ingested) already rebuilds with `--rejects`."""
    return {str(((rec.get("manifest") or {}).get("job") or {}).get("rejects") or "") for rec in reg.flow["manifests"].values()}


def rejects_to_rebuild(reg: Registry, aid: str) -> Optional[Tuple[str, Dict[int, str], int]]:
    """(job id, its owed specs, the rebuild chain's depth) for the earliest ASK job on `aid` that still owes rows and no
    manifest rebuilds yet, or None (plan 0006 J; before it, `flow next` row 9 skipped REFUSED jobs and every rebuild's
    own re-rejects, and offered rows that named no stage spec forever). The depth is how many `--rejects` rebuilds stand
    behind the job; at REJECTS_CHAIN_MAX the caller prints a STEER naming the specs instead of another rebuild."""
    rebuilt = rebuilt_jobs(reg)
    for jid, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.ASK or j.get("item") != aid or jid in rebuilt or j.get("superseded_by"):
            continue
        owed = owed_specs(reg, aid, jid)
        if owed:
            return str(jid), owed, len(rebuild_chain(reg, jid)) - 1
    return None


def _rejects_part(reg: Registry, aid: str, jid: str) -> dict:
    """The `job` record of a `--rejects J<k>` rebuild (plan 0006 B1, J): the frozen stage of that job's manifest cut to
    the specs it still owes a row (`owed_specs`), each carrying why (`rejected`: the recorder's problem, or that the job
    gave no row, or that the job was REFUSED), as one CLAIMS-only shard. Refused when the job is not an ASK job on this
    ask or owes nothing."""
    j = fs.jobs(reg.flow).get(jid)
    if j is None:
        raise Usage(f"no job {jid}")
    if j.get("role") != Role.ASK or j.get("item") != aid:
        raise Refused(f"{jid} is a {j.get('role')} job on {j.get('item')}, not an ASK job on {aid}")
    owed = owed_specs(reg, aid, jid)
    if not owed:
        raise Refused(f"{jid} owes no claim row (every spec of its stage is carried, pruned, or named no spec of the "
                      "stage); nothing to rebuild")
    stage = _job_stage(reg, j)
    specs = [dict(s, rejected=owed[s["index"]]) for s in stage.get("claims") or [] if s.get("index") in owed]
    indices = [s["index"] for s in specs]
    return {"ask": aid, "section": fs.SECTION_CLAIMS, "specs": [min(indices), max(indices)],
            "stage": dict(stage, claims=specs), "rejects": jid}


def _eval_only_part(a: dict) -> dict:
    """The `job` record of an `--eval-only` rebuild (plan 0006 F3, G5 E-4/E-5): the EVAL section alone over an empty
    stage, for an ask whose CLAIMS rows committed while its EVAL section was refused (an eval over the cap). Nothing
    is drafted, so nothing is imported twice."""
    return {"ask": a["id"], "section": fs.SECTION_EVAL, "specs": [0, 0],
            "stage": {"ask": a["id"], "round": a.get("round"), "phase": a.get("phase"), "claims": [],
                      "draft": {"generated_at": now(), "specs": 0, "eval_only": True}}}


def _spec_key(sentences: object, sid: object, finds: object) -> Tuple[tuple, str, tuple]:
    f = finds if isinstance(finds, list) else [finds]
    return (tuple(sorted(int(s) for s in (sentences or []))), str(sid or "")[:8], tuple(str(x) for x in f))


def drop_already_claimed(reg: Registry, aid: str, doc: dict) -> int:
    """Remove from a fresh draft every spec an active claim of this ask already carries (same sentences, source and
    find phrases); returns how many were dropped, recorded on the stage as `draft.already_claimed` (plan 0006 F3: G5
    J13/J14 re-imported 38 A4 claims after a full rebuild over an ask whose first shards had committed)."""
    have = set()
    for c in reg.claims.values():
        origin = c.get("origin") or {}
        if c.get("status") != STATUS_ACTIVE or origin.get("ask") != aid:
            continue
        have.add(_spec_key(origin.get("sentences"), c.get("attributed_sid"), [s.get("find") for s in c.get("segments") or []]))
    keep = [s for s in doc.get("claims") or [] if _spec_key(s.get("sentences"), s.get("sid"), s.get("find")) not in have]
    dropped = len(doc.get("claims") or []) - len(keep)
    doc["claims"] = keep
    doc.setdefault("draft", {})["already_claimed"] = dropped
    return dropped


def build_ask_job(reg: Registry, corpus: Optional[Corpus], aid: str, rejects: Optional[str] = None,
                  eval_only: bool = False) -> List[dict]:
    """An ASK worker build over one ask (plan 0006 A2, the merged eval + claims worker): `dr.draft` runs inside the
    build and the staging document is frozen into the manifest (hashed; no stage file the actor can edit, G4 a-5),
    the scope is the ask at its hash, and a draft over CLAIMS_SHARD specs adds CLAIMS-only shards of the same build.
    Refused for no such ask, a retired ask, one that has an eval, one in a closed round that is not FAILED, a closed
    phase, an ask already in an outstanding manifest, or no corpus (the draft locates in it). With `rejects` (plan
    0006 B1, `--rejects J<k>`): one CLAIMS-only shard over the claim rows job J<k> rejected, from that job's frozen
    stage (no new draft), each spec showing the recorder's problem; the ask's eval is expected to exist. With
    `eval_only` (plan 0006 F3, `--eval-only`): one EVAL-only shard over an empty stage, for an ask whose claims
    committed while its EVAL section was refused; refused when the ask has no committed claim (then the full build is
    the right one). A full build drops every spec an active claim of the ask already carries (`drop_already_claimed`)."""
    a = reg.get_ask(aid)
    problem = _ask_job_problem(reg, aid, a, rejects)
    if problem:
        raise Refused(problem)
    if corpus is None:
        raise Refused("an ASK job drafts the claims inside the build and needs the corpus (--notebook names it)")
    phase = a.get("phase") or round_record(reg, a["round"])["phase"]
    _require_phase_open(reg, phase)
    scope: Scope = fs.empty_scope()
    scope["asks"][aid] = a["hash"]
    if rejects is not None:
        job = _rejects_part(reg, aid, rejects)
        return _commit_manifests(reg, BuildSpec(Role.ASK, phase, a["round"]), [scope], extras=[{"job": job}], ask=aid,
                                 specs=len(job["stage"]["claims"]), rejects=rejects)
    if eval_only:
        if not any(c.get("status") == STATUS_ACTIVE and (c.get("origin") or {}).get("ask") == aid for c in reg.claims.values()):
            raise Refused(f"{aid} has no committed claim; `--eval-only` is for an ask whose claims committed while its "
                          f"EVAL section was refused (`manifest build --ask-job {aid}` builds the whole job)")
        job = _eval_only_part(a)
        return _commit_manifests(reg, BuildSpec(Role.ASK, phase, a["round"]), [scope], extras=[{"job": job}], ask=aid,
                                 specs=0, eval_only=True)
    doc = dr.draft(reg, corpus, aid)
    dropped = drop_already_claimed(reg, aid, doc)
    jobs = _ask_job_parts(doc)
    # Every shard scopes the same ask (a scope is never empty); each carries its own `job` record under one build id.
    return _commit_manifests(reg, BuildSpec(Role.ASK, phase, a["round"]), [scope] * len(jobs),
                             extras=[{"job": job} for job in jobs], ask=aid, specs=len(doc.get("claims") or []),
                             already_claimed=dropped)


def unrebuilt_rejects(reg: Registry, aid: str) -> Dict[str, int]:
    """{job id: specs still owed a row} on `aid` that no `--rejects` rebuild covers (plan 0006 F2, G5 E-2; J: the same
    `owed_specs` the row 9 selector and the build use): `flow status` prints the count so a row that never imports is
    on the record, not lost in silence."""
    rebuilt = rebuilt_jobs(reg)
    out: Dict[str, int] = {}
    for jid, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.ASK or j.get("item") != aid or jid in rebuilt or j.get("superseded_by"):
            continue
        n = len(owed_specs(reg, aid, jid))
        if n:
            out[str(jid)] = n
    return out


def dispose_candidates(reg: Registry, rnd: dict) -> Dict[str, str]:
    """The leads a DISPOSE worker of the open round works on (plan 0006 B2), {id: hash}: every active lead created in
    or carried into the round whose disposition is OPEN; every carried DEFERRED lead the round has not yet disposed
    (locked or not: chasing it in this round is the `deferred-chased` path, which needs no unlock; a DEFERRED the
    round wrote to a later round is its disposition, plan 0006 F1); and an unlocked lead DEFERRED to this round
    or an earlier one (`lead_problems` blocks the close on it; the worker may chase, re-defer or dispose it). A locked
    DEFERRED lead that was not carried stays the actor's (`round open --carry` is the only way to chase it)."""
    n = rnd["n"]
    carry = set(rnd.get("carry", []))
    out: Dict[str, str] = {}
    for lid, ld in sorted(reg.leads.items(), key=lambda kv: id_order(kv[0])):
        if ld.get("status") != STATUS_ACTIVE:
            continue
        kind, carried = _lead_kind(ld), lid in carry
        deferred_to = int((ld.get("disposition") or {}).get("round") or 0)
        if ((ld.get("round") == n or carried) and kind == LeadDisposition.OPEN) \
                or (carried and kind == LeadDisposition.DEFERRED and not disposed_in_round(ld, rnd)) \
                or (kind == LeadDisposition.DEFERRED and deferred_to <= n and not is_locked(ld)):
            out[lid] = ld["hash"]
    return out


def build_dispose_job(reg: Registry) -> List[dict]:
    """A DISPOSE worker build over the open round's leads (plan 0006 B2): one manifest whose scope is
    `dispose_candidates` at their hashes and whose `job` record names the round, the leads, which were carried and
    which are locked. Refused with no open round, a closed phase, nothing to dispose, or a lead already in an
    outstanding manifest (a round sample holding a carried lead: wait for its verdict, the refusal names it)."""
    rnd = open_round_record(reg)
    _require_phase_open(reg, rnd["phase"])
    leads = dispose_candidates(reg, rnd)
    if not leads:
        raise Refused(f"round {rnd['n']} holds no OPEN lead and no carried DEFERRED lead; nothing to dispose")
    scope: Scope = fs.empty_scope()
    scope["leads"] = leads
    carry = set(rnd.get("carry", []))
    job = {"round": rnd["n"], "leads": sorted(leads, key=id_order),
           "carried": sorted(set(leads) & carry, key=id_order),
           "locked": sorted((lid for lid in leads if is_locked(reg.leads[lid])), key=id_order)}
    return _commit_manifests(reg, BuildSpec(Role.DISPOSE, rnd["phase"], rnd["n"], extra={"job": job}), [scope],
                             round=rnd["n"], leads=len(leads))


# --------------------------------------------------------------------------- the COVER worker (plan 0006 H3)


def cover_scope(reg: Registry, phase: str) -> Scope:
    """What a COVER worker reads, {key: {id: hash}}: every active graded claim of the research so far, from every
    phase (a PENDING claim backs nothing until a worker grades it), and every BOUNDARY-disposed lead of any phase whose
    absence claim is active. Plan 0006 K (G7 pause 4): the scope was the phase's own claims, so 3B's COVER saw 67 claims
    and left 9 of 10 threads OPEN with "no claim from <sid>" while 3A held 10-76 active claims per source on each; the
    judging exit's bar (section 5 step 4) has always been "the threads' unlocked backing, from any phase", and 3B
    crystallizes what 3A mapped. `phase` names the territory the job backs; it no longer narrows what it may back it with."""
    scope: Scope = fs.empty_scope()
    for cid in sorted(reg.claims, key=id_order):
        c = reg.claims[cid]
        if c.get("status") == STATUS_ACTIVE and c.get("grade") != Grade.PENDING:
            scope["claims"][cid] = c["hash"]
    for lid in sorted(reg.leads, key=id_order):
        ld = reg.leads[lid]
        d = ld.get("disposition") or {}
        if (ld.get("status") == STATUS_ACTIVE and d.get("kind") == LeadDisposition.BOUNDARY
                and (reg.claims.get(str(d.get("claim"))) or {}).get("status") == STATUS_ACTIVE):
            scope["leads"][lid] = ld["hash"]
    return scope


def claims_stamp(reg: Registry, phase: str) -> str:
    """The "has the evidence changed since" key of a COVER job: the hash of `cover_scope`. A chase round's claims, a
    regrade, a retirement or a BOUNDARY disposition moves it; a lock does not (a lock lives outside the hash)."""
    return canonical_hash(cover_scope(reg, phase))


def cover_unbacked(reg: Registry, phase: str) -> Dict[str, str]:
    """{label: why} for the threads a COVER job of this phase (applied or partial, never a refused one) left unbacked
    at the current `claims_stamp` and territory sha: OPEN with the worker's `why`, rejected with the tool's message, or
    given no entry. Those are what row 16 chases; any change to either key makes them COVER's again, and so does a job
    applied under older COVER rules (plan 0006 I-4: an exact label match rejected a thread the worker had backed)."""
    t = fs.territory(reg.flow, phase)
    if t is None:
        return {}
    stamp, out = claims_stamp(reg, phase), {}
    for _, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.COVER or j.get("phase") != phase or j.get("result") == fs.JOB_REFUSED:
            continue
        a = (j.get("applied") or {}).get(fs.SECTION_COVER) or {}
        if (a.get("claims_stamp") == stamp and a.get("territory_sha") == t["sha"]
                and a.get("rules") == fs.COVER_RULES):
            out.update(a.get("unbacked") or {})
    return out


def cover_candidates(reg: Registry, phase: str) -> List[str]:
    """The threads a COVER job works on: every thread still to chase or with stale backing (the witness's `suggested`
    hint is rendered, never trusted), minus those a COVER job left unbacked at the current stamp (`cover_unbacked`).
    Empty when the phase holds nothing to back a thread with: then every thread is a chase round's."""
    import evidence_territory as tt  # noqa: PLC0415 -- evidence_territory imports this module
    t = fs.territory(reg.flow, phase)
    if t is None or not fs.scope_ids(cover_scope(reg, phase)):
        return []
    chase = fs.threads_to_chase(t)
    todo = chase + [x for x in tt.stale_backing(reg, t) if x not in chase]
    done = cover_unbacked(reg, phase)
    return [label for label in todo if label not in done]


def build_cover_job(reg: Registry, phase: str) -> List[dict]:
    """A COVER worker build (plan 0006 H3): ONE manifest (one worker must see every claim to judge one thread) whose
    scope is `cover_scope` and whose `job` names the phase, the territory {sha, version} it backs, the `claims_stamp`
    and the candidate threads. Refused on a closed phase, before the territory is frozen, with no candidate, or (as
    every build) over an item an outstanding manifest holds."""
    _require_phase_open(reg, phase)
    t = fs.territory(reg.flow, phase)
    if t is None:
        raise Refused(f"phase {phase} has no frozen territory; the mapping exit freezes it (`phase exit-request`)")
    threads = cover_candidates(reg, phase)
    if not threads:
        raise Refused(f"phase {phase} has no thread for a COVER job: every thread is backed, the last COVER job at this "
                      "evidence left the rest OPEN for a chase round, or the phase holds no graded claim")
    scope = cover_scope(reg, phase)
    job = {"phase": phase, "territory": {"sha": t["sha"], "version": t["version"]},
           "claims_stamp": canonical_hash(scope), "threads": threads}
    return _commit_manifests(reg, BuildSpec(Role.COVER, phase, None, extra={"job": job}), [scope],
                             phase=phase, threads=len(threads))


# --------------------------------------------------------------------------- the FINDINGS worker (plan 0006 K, K-10)


def findings_scope(reg: Registry) -> Scope:
    """What a FINDINGS worker reads, {key: {id: hash}}: every active graded claim of the research (a PENDING claim
    supports nothing until a worker grades it). G7 reached the CRITIC with zero findings: no role wrote them, and the
    dispatcher never types a judgment."""
    scope: Scope = fs.empty_scope()
    for cid in sorted(reg.claims, key=id_order):
        c = reg.claims[cid]
        if c.get("status") == STATUS_ACTIVE and c.get("grade") != Grade.PENDING:
            scope["claims"][cid] = c["hash"]
    return scope


def findings_stamp(reg: Registry) -> str:
    """The "has the evidence changed since the last FINDINGS pass" key: the hash of `findings_scope`."""
    return canonical_hash(findings_scope(reg))


def findings_pending(reg: Registry) -> bool:
    """Whether a FINDINGS pass is owed: no FINDINGS job that added or rejected anything ran at the current stamp. A
    pass that applied at this evidence settles it (whatever it added); new claims (a reopened phase, a chase) move the
    stamp and a new pass is owed. A REFUSED pass does not settle it (the refused streak bounds the rebuilds)."""
    stamp = findings_stamp(reg)
    for _, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.FINDINGS or j.get("result") not in (fs.JOB_APPLIED, fs.JOB_PARTIAL):
            continue
        if ((j.get("applied") or {}).get(fs.SECTION_FINDINGS) or {}).get("claims_stamp") == stamp:
            return False
    return bool(fs.scope_ids(findings_scope(reg)))


def build_findings_job(reg: Registry) -> List[dict]:
    """A FINDINGS worker build (plan 0006 K, K-10): ONE manifest whose scope is every active graded claim, whose `job`
    carries the claims stamp, every phase's territory version and the existing findings. Built once every phase with a
    round is CLOSED and nothing is outstanding (findings are made after the research, from witnessed claims); refused
    while a pass at this evidence already applied."""
    _require_quiet(reg, "manifest build --findings-job")
    phases = sorted({str(r.get("phase")) for r in reg.flow["rounds"].values()})
    if not phases:
        raise Refused("no round has run; there is nothing to draw findings from")
    open_phases = [p for p in phases if not fs.phase_closed(reg.flow, p)]
    if open_phases:
        raise Refused(f"phase(s) {open_phases} are still OPEN; the FINDINGS worker runs once every phase is CLOSED")
    if not findings_pending(reg):
        raise Refused("a FINDINGS job already ran at this evidence (the claims have not changed since); the CRITIC is next")
    scope = findings_scope(reg)
    job = {"claims_stamp": findings_stamp(reg),
           "territories": {p: (fs.territory(reg.flow, p) or {}).get("version") for p in phases},
           "existing": sorted((fid for fid, f in reg.findings.items() if f.get("status") == STATUS_ACTIVE), key=id_order)}
    return _commit_manifests(reg, BuildSpec(Role.FINDINGS, None, None, extra={"job": job}), [scope],
                             claims=len(scope["claims"]))


REMEDIATE_SHARD = 10       # FAILED claims and leads per REMEDIATE worker shard (plan 0006 C1); an ask is a shard of its own


def _contested_by_job(reg: Registry, iid: str, item: dict) -> Optional[str]:
    """The ingested REMEDIATE job that recorded `contest` for this item at its current hash, or None (plan 0006 C1):
    the one job outcome that leaves an item unchanged on purpose, so the next step is `--remediate --contest`."""
    for jid, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != Role.REMEDIATE:
            continue
        rec = ((j.get("applied") or {}).get(fs.SECTION_REMEDIATE) or {}).get("contested") or {}
        if (rec.get(iid) or {}).get("hash") == item["hash"]:
            return jid
    return None


def remediate_candidates(reg: Registry) -> Tuple[Dict[str, str], List[str], Dict[str, str], List[str]]:
    """What a REMEDIATE worker works on (plan 0006 C1): ({FAIL-set item: hash} still active, unlocked and unchanged
    since its FAIL and not contested by a job; the items changed since their FAIL (a job or the actor already remediated
    them: `--remediate` judges them); {item: job} contested by a job at their current hash; the retired ones (their
    successors are `--remediate`'s)). The remediation must be open."""
    failed = fs.failed(reg.flow)
    candidates: Dict[str, str] = {}
    changed: List[str] = []
    contested: Dict[str, str] = {}
    retired: List[str] = []
    for iid, f in sorted(failed.items(), key=lambda kv: id_order(kv[0])):
        _, item = reg.find_item(iid)
        if item is None or item.get("status") == STATUS_RETIRED:
            retired.append(iid)
        elif item["hash"] != f.get("hash") or is_locked(item):
            changed.append(iid)
        elif (jid := _contested_by_job(reg, iid, item)):
            contested[iid] = jid
        else:
            candidates[iid] = item["hash"]
    return candidates, changed, contested, retired


def _remediate_shards(scope: Scope) -> List[Scope]:
    """REMEDIATE job shards (plan 0006 C1): every FAILED ask is a shard of its own (its brief carries every sentence
    and passage, the ASK brief's size), the claims and leads in parts of REMEDIATE_SHARD."""
    parts: List[Scope] = []
    for aid, h in scope.get("asks", {}).items():
        part: Scope = fs.empty_scope()
        part["asks"][aid] = h
        parts.append(part)
    rest = [(key, iid, h) for _, key in SCOPE_KEYS if key != "asks" for iid, h in scope.get(key, {}).items()]
    for i in range(0, len(rest), REMEDIATE_SHARD):
        part = fs.empty_scope()
        for key, iid, h in rest[i:i + REMEDIATE_SHARD]:
            part[key][iid] = h
        parts.append(part)
    return parts


def build_remediate_job(reg: Registry) -> List[dict]:
    """A REMEDIATE worker build (plan 0006 C1) over `remediate_candidates`: the FAILED items still unchanged since
    their FAIL, grouped per (phase, round) of the failing verdicts as `build_remediation` groups, each build's
    `remediates` record rendering the prior FAIL and `job {items, failed, verdicts, changed, contested}` naming what the
    worker re-reads whole. A job is no cycle (R4). Refused with no open remediation, when every FAILED item is already
    changed or contested (then `manifest build --remediate [--contest ...]` is the step), or when every one is retired
    (its successors wait for `--remediate`); a clash with an outstanding manifest is `_refuse_unbuildable`'s. Returns []
    when settling closed the remediation."""
    rem = reg.flow.get("remediation")
    if not rem:
        raise Refused("no remediation is open; a REMEDIATE job works the FAIL set a witness opened")
    settled = settle_retired(reg)
    rem = reg.flow.get("remediation")
    if not rem:
        reg.flow_event("remediation-close", settled=settled,
                       reason="every FAILED item was retired and its successors are locked")
        return []
    candidates, changed, contested, retired = remediate_candidates(reg)
    if not candidates:
        if changed or contested:
            flag = f" --contest {' --contest '.join(sorted(contested, key=id_order))}" if contested else ""
            raise Refused(f"every FAILED item is already remediated ({changed or 'none'}) or contested by a job "
                          f"({sorted(contested, key=id_order) or 'none'}); `manifest build --remediate{flag}` puts them "
                          "before a fresh witness")
        raise Refused(f"every FAILED item ({retired}) is retired; its successors are judged by `manifest build --remediate`")
    failed = fs.failed(reg.flow)
    built: List[dict] = []
    for (phase, round_no), group in _by_verdict_round(reg, {iid: failed[iid] for iid in candidates}):
        if phase is not None and fs.phase_closed(reg.flow, phase):
            phase = None                        # as `build_remediation`: judged under no phase (pyreview Phase B C1)
        scope: Scope = fs.empty_scope()
        for iid in group:
            kind, _ = reg.find_item(iid)
            scope[fs.SCOPE_KEY_OF[kind]][iid] = candidates[iid]
        verdicts = sorted({failed[i]["verdict"] for i in group}, key=id_order)
        remediates = {"verdicts": verdicts, "verdict": None,
                      "manifests": [reg.flow["verdicts"][x]["manifest"] for x in verdicts],
                      "failed": sorted(group, key=id_order), "retired": [], "settled": settled}
        parts = _remediate_shards(scope)
        extras = [{"job": {"items": sorted(fs.scope_ids(part), key=id_order),
                           "failed": {iid: failed[iid]["hash"] for iid in fs.scope_ids(part)},
                           "verdicts": verdicts, "changed": changed, "contested": contested}} for part in parts]
        built += _commit_manifests(reg, BuildSpec(Role.REMEDIATE, phase, round_no, remediates=remediates), parts,
                                   extras=extras, items_failed=len(group))
    return built


def void_manifest(reg: Registry, prefix: str, reason: str) -> dict:
    """`manifest void SHA`: an OUTSTANDING manifest built on a wrong scope (a failed import, a stale set) is VOID
    (plan 0003 A12, T-0002-g-29b); ingest refuses a VOID manifest by name, as after a corpus recheck. A manifest a
    witness has already run on is never voided (pyreview Phase A Security-Ops): that witness is the manifest's
    verdict (T-0002-c-2) and is ingested, so a FAIL in flight cannot be discarded nor its cycle handed back. A witness
    recorded as dead (plan 0004 A4) is no verdict and does not block the void, unless it died after its brief."""
    import evidence_transcript as tr  # noqa: PLC0415 -- depends only on evidence_io; the transcript tree is read here only
    if not reason.strip():
        raise Usage("--reason must say why the manifest is voided")
    rec = find_manifest(reg, prefix)
    m = rec["manifest"]
    if rec["status"] != OUTSTANDING:
        raise Refused(f"manifest {m['sha'][:12]} is {rec['status']}; only an OUTSTANDING manifest is voided")
    dead = fs.died_agents(rec)
    ran = [aid for aid, _ in tr.sibling_witnesses(fs.render_prompt(m), rec.get("built_at")) if aid not in dead]
    if ran:
        raise Refused(f"manifest {m['sha'][:12]} already has witness transcript(s) {ran}; a manifest a witness has run on "
                      "is ingested, never voided (`verdict ingest --agent <id>`)")
    judging = sorted(str(d.get("agent")) for d in fs.died(rec) if d.get("briefed", True))
    if judging:
        # pyreview A Security-Ops: a witness that died after its brief had begun judging; voiding would let the items it
        # was judging be edited with no FAIL ever recorded. The manifest takes its retry instead.
        raise Refused(f"manifest {m['sha'][:12]} had witness(es) {judging} die while judging; spawn a fresh witness with "
                      f"the same prompt (`manifest prompt {m['sha'][:12]}`), never a void")
    rec.update(status=fs.VOID, voided_at=now(), void_reason=f"voided by the actor: {reason}")
    give_back_cycle(reg, m, "void")
    reg.flow_event("manifest-void", manifest=m["sha"], reason=reason, witnesses=sorted(dead))
    return rec


def _judged_nothing(reg: Registry, r: dict) -> bool:
    """A manifest record that cost its round no judging: VOID, or ingested from a witness refused on procedure for the
    first time in a row on its scope (a repeated refusal costs its cycle: evidence_verdict._repeat_refusal)."""
    if r["status"] == fs.VOID:
        return True
    v = reg.flow["verdicts"].get(r.get("verdict") or "") or {}
    return r["status"] == fs.INGESTED and bool(v.get("refused")) and bool(v.get("free_refusal"))


def give_back_cycle(reg: Registry, m: dict, why: str) -> bool:
    """A build none of whose shards judged anything (every one VOID or a PROCEDURAL refusal: plan 0004 A4, d-6) is no
    cycle of its round (A9). Only the round's latest cycle is given back; an earlier build while a later one is
    stamped keeps its number and is marked (the counter never falls below a stamped cycle; pyreview Phase A
    Correctness). Returns whether the counter moved."""
    if not m.get("cycle") or not _build_judged_nothing(reg, m):
        return False
    rnd = round_record(reg, m["round"])
    if int(rnd.get("cycles") or 0) == m["cycle"]:
        rnd["cycles"] = m["cycle"] - 1
        rnd["cycle_builds"] = [b for b in rnd.get("cycle_builds") or [] if b.get("build") != m.get("build")]
        return True
    _mark_cycle_build(rnd, m.get("build"), why)
    return False


def _build_judged_nothing(reg: Registry, m: dict) -> bool:
    """Every shard of m's build judged nothing (VOID or a PROCEDURAL refusal)."""
    return all(_judged_nothing(reg, r) for r in reg.flow["manifests"].values()
               if r["manifest"].get("build") == m.get("build"))


def _mark_cycle_build(rnd: dict, build: Optional[str], why: str) -> None:
    """Mark a stamped cycle build that keeps its number (a later cycle is stamped) with why it judged nothing."""
    for b in rnd.get("cycle_builds") or []:
        if b.get("build") == build:
            b[why] = True


def stuck_remediation(reg: Registry) -> List[str]:
    """The FAIL-set items no build can scope and no verb settles (plan 0004 R1, the d-7 shape): active, outside the point
    of use and its successors (a FINDING or REMEDIATION build reaches those whatever their phase), and every phase they
    belong to CLOSED (so `_refuse_unbuildable` refuses them). A retired entry settles through its successors."""
    use = use_exempt(reg)
    out = []
    for iid in fs.failed(reg.flow):
        _, item = reg.find_item(iid)
        if item is None:
            out.append(iid)
            continue
        if item.get("status") == STATUS_RETIRED or iid in use:
            continue
        phases = reg.phases_of([iid])
        if phases and all(fs.phase_closed(reg.flow, p) for p in phases):
            out.append(iid)
    return sorted(out, key=id_order)


def _require_quiet(reg: Registry, what: str = "the build") -> None:
    """No round open, no remediation open, no CONTESTED item, no manifest outstanding. A remediation that holds only
    stuck items (`stuck_remediation`) is a dead end, not a wait: it raises DeadEnd with the drop as its correction."""
    if reg.flow.get("open_round") is not None:
        raise Refused(f"round {reg.flow['open_round']} is open")
    if reg.flow.get("remediation"):
        failed = sorted(fs.failed(reg.flow), key=id_order)
        stuck = stuck_remediation(reg)
        if stuck and stuck == failed:
            raise DeadEnd(f"the open remediation holds only {stuck}, which no build can scope (every phase they belong to "
                          "is CLOSED and nothing at the point of use rests on them), so it never closes and "
                          f"{what} waits for good", blocked=what,
                          correction={"verb": "drop-remediation", "items": stuck,
                                      "effect": f"drop {stuck} from the remediation with their hashes recorded on the "
                                                f"decision; the remediation closes and {what} can run"})
        raise Refused(f"a remediation is open ({failed}); fix the FAILed items and `manifest build --remediate` before "
                      f"{what}")
    if live := contested_live(reg):
        raise Refused(f"{sorted(live, key=id_order)} are CONTESTED; `manifest build --tiebreak` settles them first")
    if busy := outstanding(reg):
        raise Refused(f"{len(busy)} manifest(s) are outstanding")


def _require_backed_territory(reg: Registry, phase: str) -> None:
    """A judging exit needs every frozen thread chased (T-0002-f-11, user decision 2026-10-28): none OPEN, every
    COVERED / BOUNDARY one backed, and no backing gone stale. Before exit #1 there is nothing to chase."""
    import evidence_territory as tt  # noqa: PLC0415 -- evidence_territory imports this module
    t = fs.territory(reg.flow, phase)
    chase, stale = fs.threads_to_chase(t), tt.stale_backing(reg, t)
    if chase or stale:
        raise Refused(f"phase {phase} territory v{t['version']}: {len(chase)} thread(s) still to chase "
                      f"{[delimited(x, 80) for x in chase][:8]} and {len(stale)} with stale backing "
                      f"{[delimited(x, 80) for x in stale][:8]}. Chase each in a round, then `territory propose "
                      f"--phase {phase} --label L --status COVERED --claims C1,C2` or `--status BOUNDARY --lead L`; "
                      "or raise CLOSE_BY_DECISION to carry them as named gaps")


def build_exit(reg: Registry, phase: str) -> List[dict]:
    """An EXIT manifest for phase P. Its scope is the frozen territory's unlocked backing from any phase (user decision
    2026-10-29, "Unlocked backing only"): COVERED claims, BOUNDARY leads and their absence claims, and the premises of
    those claims; locked backing is shown as locked context. The mapping exit (#1, nothing frozen) has an empty
    scope. Refused while a round, a remediation, a CONTESTED item or a manifest is open, while a closed round of the
    phase has no witness build, while a frozen thread is still to chase, and (a judging exit) while a claim at the
    point of use carries an unanswered premise_moved flag."""
    _require_phase_open(reg, phase)
    _require_quiet(reg, f"the exit of phase {phase}")
    if not phase_rounds(reg, phase):
        raise Refused(f"phase {phase} has no round")
    _require_sampled(reg, phase, f"phase {phase} exits")
    _require_backed_territory(reg, phase)
    if fs.territory(reg.flow, phase) is not None:
        uz.refuse_flagged(reg, f"phase {phase} exits")
        _require_falsification_probe(reg, phase)
    scope = _unlocked(reg, uz.ids_by_key(reg, uz.backing_use(reg, phase)), set())
    import evidence_territory as tt   # noqa: PLC0415 -- evidence_territory imports this module
    extra = {"closed_threads": tt.closed_threads(reg, phase), "thread_basis": tt.thread_bases(reg, phase)}
    return _commit_manifests(reg, BuildSpec(Role.EXIT, phase, extra={k: v for k, v in extra.items() if v}), _shards(scope))


def _require_falsification_probe(reg: Registry, phase: str) -> None:
    """Plan 0005 B8 (methodology SKILL.md 3B, Alexander's Question; critical-core `falsification`, blocker): the judging
    exit of the central-question phase needs one ask of that phase tagged `--probe falsification`. One tag on one ask;
    the refusal names the step. A phase that is not the central one, and a mapping exit, are not checked."""
    if phase != fs.CENTRAL_PHASE or fs.probe_asks(reg.asks, fs.PROBE_FALSIFICATION, phase):
        return
    raise Refused(f"phase {phase} is the central-question phase and holds no falsification probe; before its judging "
                  f"exit, ask what would disprove the central claim through `evidence.py ask --probe {fs.PROBE_FALSIFICATION} "
                  f"--prompt-file q.txt --notebook <ID>` in a round of {phase} (methodology 3B: Alexander's Question), "
                  "eval it, close the round and build its sample, then request the exit again")


def exit_request(reg: Registry, phase: str) -> List[dict]:
    """`phase exit-request`: build the EXIT manifest(s) and count the request on the phase record."""
    built = build_exit(reg, phase)
    rec = reg.flow.setdefault("phases", {}).setdefault(phase, {"status": fs.PHASE_OPEN})
    rec["exit_requests"] = int(rec.get("exit_requests") or 0) + 1
    reg.flow_event("phase-exit-request", phase=phase, manifests=[m["sha"] for m in built])
    return built


def build_critic(reg: Registry) -> List[dict]:
    """The completeness CRITIC manifest over the whole registry (plan 0003 D1): refused until every phase that has a
    round is CLOSED, the registry is quiet, every item at the point of use (findings, their supports and againsts,
    territory backing, their premises) is locked or carried unchanged as a named gap by a decision closure, and none
    of those claims carries an unanswered premise_moved flag. Exploration items no witness judged are expected; the
    brief lists them. The scope is empty and the locked context is every finding, so the critic judges coverage,
    never grades."""
    _require_quiet(reg, "manifest build --critic")
    phases = sorted({r["phase"] for r in reg.flow["rounds"].values()})
    if not phases:
        raise Refused("no phase has a round; nothing to certify")
    open_phases = [p for p in phases if not fs.phase_closed(reg.flow, p)]
    if open_phases:
        raise Refused(f"phase(s) {open_phases} are not closed; the CRITIC certifies completeness only after every "
                      "phase exited clean or was closed by decision")
    use = uz.point_of_use(reg)
    gaps = uz.named_gap_items(reg)
    unlocked = [iid for iid in uz.unlocked_at_use(reg, use) if iid not in gaps]
    if unlocked:
        raise Refused(f"{unlocked[:8]} are at the point of use ({'; '.join(use[i][0] for i in unlocked[:8])}) and no "
                      "witness has locked them; `manifest build --finding F<n>` (or the exit of their phase) judges "
                      "them first")
    uz.refuse_flagged(reg, "the CRITIC", use)
    return _commit_manifests(reg, BuildSpec(Role.CRITIC, None), _shards(fs.empty_scope()))


def find_manifest(reg: Registry, prefix: str) -> dict:
    """The manifest record whose sha starts with prefix (at least 12 hex chars); unique or Usage."""
    if not re.fullmatch(r"[0-9a-f]{12,64}", prefix or ""):
        raise Usage("a manifest is named by at least 12 hex characters of its sha")
    hits = [rec for sha, rec in reg.flow["manifests"].items() if sha.startswith(prefix)]
    if len(hits) != 1:
        raise Usage(f"{len(hits)} manifests match {prefix}")
    return hits[0]


# --------------------------------------------------------------------------- state and the gate projection


def sample_rows(reg: Registry) -> Dict[str, dict]:
    """Every round sample by manifest sha prefix: its record, round, status and verdict."""
    return {sha[:12]: dict(rec["manifest"]["sample"], round=rec["manifest"]["round"], status=rec["status"],
                           verdict=rec["verdict"]) for sha, rec in fs.sample_manifests(reg.flow)}


def flow_status(reg: Registry) -> dict:
    """Everything `flow status` shows: the gate, rounds, samples (plan 0003 B2), the point of use and the unwitnessed
    exploration items (D1), manifests, verdicts, remediation, CONTESTED items, premise_moved flags, in-round cycles,
    escalations, reopened claims, phases and every item's review state."""
    live = contested_live(reg)                 # once for the whole status (pyreview Phase A, P15-R12)
    use = uz.point_of_use(reg)
    return {"gate": gate_block(reg), "rounds": reg.flow["rounds"], "samples": sample_rows(reg),
            "unsampled_rounds": unsampled_rounds(reg), "point_of_use": uz.use_summary(reg, use),
            "unwitnessed_exploration": uz.unwitnessed_exploration(reg, use),
            "manifests": {sha[:12]: {"role": rec["manifest"]["role"], "phase": rec["manifest"].get("phase"),
                                     "status": rec["status"], "verdict": rec["verdict"], "job": rec.get("job"),
                                     "built_at": rec.get("built_at"),
                                     "died": len(fs.died(rec))} for sha, rec in reg.flow["manifests"].items()},
            "verdicts": {vid: {"result": v["result"], "role": v["role"], "agent": v["agent"]}
                         for vid, v in reg.flow["verdicts"].items()},
            # Plan 0006: every worker job, the data twin of a verdict (`job show J<n>` prints one whole).
            "jobs": {jid: {"result": j["result"], "role": j["role"], "agent": j["agent"], "manifest": j["manifest"][:12],
                           "item": j.get("item"), "applied": j.get("applied"), "rejected": len(j.get("rejected") or []),
                           "refused": j.get("refused")} for jid, j in fs.jobs_in_order(reg.flow)},
            # Plan 0006 F2: rejected claim rows no rebuild has covered, per ask (G5 lost 8 in silence).
            "unrebuilt_rejects": {aid: rows for aid in sorted(reg.asks, key=id_order)
                                  for rows in [unrebuilt_rejects(reg, aid)] if rows},
            "remediation": reg.flow.get("remediation"), "contested": live,
            "premise_moved": {cid: c["premise_moved"] for cid, c in sorted(reg.claims.items(), key=lambda kv: id_order(kv[0]))
                              if c.get("status") == STATUS_ACTIVE and c.get("premise_moved")},
            # Every round that has taken a cycle, and the open round even at 0 (plan 0003 C5: the actor sees the count
            # against the ceiling while the round is live).
            "cycles": {n: {"cycles": r.get("cycles") or 0, "ceiling": fs.ROUND_STALL_AT}
                       for n, r in reg.flow["rounds"].items() if r.get("cycles") or r.get("status") == fs.ROUND_OPEN},
            "escalations": reg.flow.get("escalations", []),
            "reopened": reg.flow.get("reopened", {}), "phases": reg.flow.get("phases") or {},
            "review": {iid: review_state(reg, iid, live) for kind, _ in ITEM_KINDS for iid in reg.item_map(kind)}}


def review_state(reg: Registry, iid: str, live: Optional[Dict[str, dict]] = None) -> str:
    """LOCKED, FAILED (awaiting remediation), CONTESTED (awaiting a tiebreak), RETIRED, REOPENED (by a corpus recheck)
    or PENDING. `live` is `contested_live(reg)` when the caller already has it (flow_status asks once per item)."""
    _, item = reg.find_item(iid)
    if item is None:
        raise Usage(f"no item {iid}")
    if item.get("status") == STATUS_RETIRED:
        return "RETIRED"
    if is_locked(item):
        return "LOCKED"
    if iid in fs.failed(reg.flow):
        return "FAILED"
    if iid in (contested_live(reg) if live is None else live):
        return "CONTESTED"
    if iid in reg.flow.get("reopened", {}):
        return "REOPENED"
    return "PENDING"


def gate_block(reg: Registry) -> dict:
    """The projection the hooks read (witness-state `gate`): never the source of truth, always
    rebuilt from the registry after a transition."""
    n = reg.flow.get("open_round")
    rnd = reg.flow["rounds"].get(str(n)) if n is not None else None
    escalations = reg.open_escalations()
    rem = reg.flow.get("remediation")
    asks_used = len(rnd["asks"]) if rnd else 0
    last = fs.latest_verdict(reg.flow)
    phases = reg.flow.get("phases") or {}
    return {
        "schema": 2, "notebook": reg.data.get("notebook"), "registry_head": reg.data.get("head"),
        "registry_events": len(reg.data["events"]),
        "open_round": n, "round_asks": asks_used, "round_ask_cap": ROUND_ASK_CAP,
        "round_attempts": [f["id"] for f in fs.round_attempts(reg.flow, n)],       # plan 0005 B2: X<n> count too
        "remediation_open": rem is not None, "remediation_failed": sorted(rem["failed"], key=id_order) if rem else [],
        "contested": sorted(contested_live(reg), key=id_order),
        "outstanding_manifests": sorted(sha[:12] for sha in outstanding(reg)),
        "escalation": sorted({e["kind"] for e in escalations}) or None, "escalations": [e["id"] for e in escalations],
        "exit_fails": dict(reg.flow.get("exit_fails", {})),
        "closed_phases": sorted(p for p, r in phases.items() if r.get("status") == fs.PHASE_CLOSED),
        "asks_allowed": asks_allowed(reg)[0],
        "last_verdict": ({"id": last["id"], "phase": last.get("phase"), "role": last.get("role"),
                          "result": last["result"], "at": last.get("at")} if last else None),
        # An ingested CRITIC PASS certifies; it stands only while the items it judged are unchanged and no
        # phase is open (fs.certificate_stands). `terminated` is a recorded `close-terminal` decision. Until
        # then both are False, and witness.update_gate copies them over the legacy top-level fields.
        "completeness_certified": fs.certificate_stands(reg.data, reg.items_sha()),
        "terminated": bool(reg.flow.get("terminated")), "updated_at": now(),
    }
