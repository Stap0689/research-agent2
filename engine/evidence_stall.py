#!/usr/bin/env python3
"""evidence_stall.py -- the in-round cost ceiling (plan 0003 Phase A, A8 and A9).

Plan 0002's loop controls (ITEM_STALL per item id, EXIT_STALL, TERMINATE, the CRITIC) sat at phase exit or
counted per id, and the G1 pilot's loop lived inside a round: one lineage ran seven generations and six
FAILs (C60 -> C116), round 3 took thirteen builds, and nothing stopped either (handoff 0009 P3). This module
holds what bounds that loop:

  * `lineage_fails`: the REMEDIATION FAILs along an item's whole lineage (its declared predecessors,
    transitively) since the user last chose `continue`; ITEM_STALL counts these, so a fix that is a new id
    does not restart the count;
  * `round_cycle_record` / `render_round_cycle_record`: what the user sees on ROUND_STALL, mirroring the exit
    cycle record (`evidence_territory.cycle_record`): every build of the round with its role, cycle number,
    verdicts and FAILs, the round's FAIL set and CONTESTED items, and the lineage behind each FAILED item;
  * `retire_remaining`: what the `retire-remaining` decision applies: every still-FAILED claim or lead of the
    round is retired with the escalation as its reason (it can back nothing), the rest leave the remediation.

Imports flow, flow_state, the store, the schema constants and evidence_io; `evidence_verdict`, `evidence_escalation`
and `evidence_phase_cli` import this module.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from collections import Counter
from typing import Dict, List, Optional

import evidence_flow as fl
import evidence_flow_state as fs
from evidence_flow_state import EscalationKind, Outcome, Role
from evidence_io import printable
from evidence_schema import STATUS_ACTIVE
from evidence_store import Registry


# --------------------------------------------------------------------------- lineage-aware ITEM_STALL (A8)


def lineage_chain(reg: Registry, iid: str) -> List[str]:
    """The item and its ancestors, nearest first."""
    return [iid] + fl.ancestors(reg, iid)


def lineage_fails(reg: Registry, iid: str) -> List[dict]:
    """The REMEDIATION verdicts that FAILed item iid or any ancestor in its lineage since the user last chose
    `continue` on an ITEM_STALL raised for that lineage: [{verdict, item, reason}] in verdict order. ROUND and
    TIEBREAK FAILs are the first FAIL that opens a remediation and do not count; the ceiling is on remediation
    cycles (memory: witness-loop-needs-cost-ceiling)."""
    chain = lineage_chain(reg, iid)
    ids = set(chain)
    since = max((e.get("resolved_at") or "" for e in reg.flow.get("escalations", [])
                 if e["kind"] == EscalationKind.ITEM_STALL and e.get("decision") == "continue"
                 and (e.get("item") in ids or set(e.get("lineage") or []) & ids)), default="")
    out: List[dict] = []
    for vid, v in fs.verdicts_in_order(reg.flow):
        if v.get("role") != Role.REMEDIATION or (v.get("at") or "") <= since:
            continue
        for iid in chain:
            o = v["outcomes"].get(iid) or {}
            if o.get("outcome") == Outcome.FAILED:
                out.append({"verdict": vid, "item": iid, "reason": o.get("reason")})
    return out


# --------------------------------------------------------------------------- the round cycle record (A9)


def _round_builds(reg: Registry, n: int) -> List[dict]:
    """Every build of round n in build order: role, cycle number, shards, verdicts with results, FAILED and
    CONTESTED items and the FAIL reasons."""
    builds: Dict[str, dict] = {}
    recs = sorted((rec for rec in reg.flow["manifests"].values() if rec["manifest"].get("round") == n),
                  key=lambda rec: rec.get("built_at") or "")
    for rec in recs:
        m = rec["manifest"]
        if m["build"] not in builds:
            builds[m["build"]] = {"build": m["build"], "role": m["role"], "cycle": m.get("cycle") or 0, "shards": 0,
                                  "items": 0, "verdicts": [], "failed": [], "contested": [], "fail_reasons": Counter(),
                                  "status": []}
        b = builds[m["build"]]
        b["shards"] += 1
        b["items"] += sum(len(part) for part in m["scope"].values())
        b["status"].append(rec["status"])
        v = reg.flow["verdicts"].get(rec.get("verdict") or "")
        if v is None:
            continue
        b["verdicts"].append([v["id"], v["result"]])
        for iid, o in v["outcomes"].items():
            if o["outcome"] == Outcome.FAILED:
                b["failed"].append(iid)
                b["fail_reasons"][o.get("reason") or "FAILED"] += 1
            elif o["outcome"] == Outcome.CONTESTED:
                b["contested"].append(iid)
                b["fail_reasons"]["contested:" + str(o.get("reason"))] += 1
        if v.get("refused"):
            b["fail_reasons"]["refused"] += 1
    return [dict(b, fail_reasons=dict(b["fail_reasons"])) for b in builds.values()]


def round_items(reg: Registry, n: int, items: Dict[str, dict]) -> List[str]:
    """The ids among `items` (a FAIL set or the contested record) whose verdict belongs to round n."""
    return sorted((iid for iid, rec in items.items()
                   if (reg.flow["verdicts"].get(rec.get("verdict")) or {}).get("round") == n), key=fs.id_order)


def active_round_items(reg: Registry, n: int, items: Dict[str, dict]) -> List[str]:
    """`round_items` without the RETIRED entries (a retired FAIL-set item waits in the set only until its successors
    lock): the items a decision can still act on."""
    return [iid for iid in round_items(reg, n, items) if (reg.find_item(iid)[1] or {}).get("status") == STATUS_ACTIVE]


def round_cycle_record(reg: Registry, n: int) -> dict:
    """What the user decides on at ROUND_STALL: the round's builds and cycles against the ceiling, its FAIL set (the
    active items, with each one's lineage; the retired entries awaiting their successors listed apart), its CONTESTED
    items, how many of its items are locked, open escalations."""
    rnd = fl.round_record(reg, n)
    failed = active_round_items(reg, n, fs.failed(reg.flow))
    failed_set = set(failed)
    retired = [i for i in round_items(reg, n, fs.failed(reg.flow)) if i not in failed_set]
    active, locked = fl.member_counts(reg, fl.round_members(reg, n))
    return {"round": n, "phase": rnd["phase"], "cycles": int(rnd.get("cycles") or 0), "ceiling": fs.ROUND_STALL_AT,
            "builds": _round_builds(reg, n), "failed": failed, "retired_awaiting_successors": retired,
            "lineages": {iid: lineage_chain(reg, iid) for iid in failed},
            "contested": round_items(reg, n, fl.contested_live(reg)),
            "items": {"active": active, "locked": locked},
            "escalations": [{"id": e["id"], "kind": e["kind"], "round": e.get("round"), "item": e.get("item")}
                            for e in reg.open_escalations()]}


def render_round_cycle_record(rec: dict) -> str:
    """The round cycle record as the text the actor pastes before asking the user."""
    lines = [f"ROUND CYCLE RECORD round {rec['round']} (phase {rec['phase']}): {rec['cycles']} in-round cycle(s) against a "
             f"ceiling of {rec['ceiling']}; {len(rec['builds'])} build(s); items locked {rec['items']['locked']}/"
             f"{rec['items']['active']}"]
    for b in rec["builds"]:
        lines.append(f"  build {b['build']} {b['role']} cycle {b['cycle']}: {b['shards']} shard(s), {b['items']} item(s); "
                     f"verdicts {b['verdicts'] or 'outstanding'}; FAILED {b['failed'] or 'none'}; "
                     f"CONTESTED {b['contested'] or 'none'}; reasons {b['fail_reasons'] or 'none'}")
    lines.append(f"  FAIL set of the round: {rec['failed'] or 'none'}"
                 + (f"; retired entries awaiting their successors {rec['retired_awaiting_successors']}"
                    if rec.get("retired_awaiting_successors") else ""))
    for iid, chain in rec["lineages"].items():
        if len(chain) > 1:
            lines.append(f"    {iid} lineage: {' <- '.join(chain)}")
    lines.append(f"  CONTESTED (awaiting a tiebreak): {rec['contested'] or 'none'}; "
                 f"open escalations {rec['escalations'] or 'none'}")
    lines.append("  Options: retire-remaining (every still-FAILED claim or lead of the round is retired with the stall as "
                 "its reason and backs nothing) or continue (another cycle; the counter restarts).")
    return "\n".join(printable(x) for x in lines)


# --------------------------------------------------------------------------- retire-remaining


def retire_remaining(reg: Registry, esc: dict) -> dict:
    """Apply `retire-remaining` on a ROUND_STALL: every still-FAILED claim or lead whose failing verdict belongs
    to the round is retired with the escalation as its reason (a retired premise cascades to its dependents, as
    any retire does), a FAILED finding too (plan 0004 A3); a FAILED ask, which has no retirement, leaves the remediation
    with the escalation named. Returns what was applied (recorded on the escalation)."""
    n = esc["round"]
    targets = active_round_items(reg, n, fs.failed(reg.flow))
    retired, dropped = [], []
    why = f"ROUND_STALL {esc['id']}: decision retire-remaining"
    for iid in targets:
        kind, _ = reg.find_item(iid)
        if kind == "claim":
            reg.retire_claim(iid, f"ROUND_STALL {esc['id']}: stall", unlock=True, unlock_reason=why,
                             by=f"{fs.BY_DECISION}{esc['id']}")
            retired.append(iid)
        elif kind == "lead":
            reg.retire_lead(iid, f"ROUND_STALL {esc['id']}: stall", unlock=True, unlock_reason=why,
                            by=f"{fs.BY_DECISION}{esc['id']}")
            retired.append(iid)
        elif kind == "finding":                         # plan 0004 A3: a finding retires, as ITEM_STALL's `retire` does
            reg.retire_finding(iid, f"ROUND_STALL {esc['id']}: stall", unlock=True, unlock_reason=why)
            retired.append(iid)
        else:                                           # an ask: no retirement exists for it
            dropped.append(iid)
    fs.drop_failed(reg.flow, dropped)
    settled = fl.settle_retired(reg)                    # the retired entries (and their now-retired successors) leave
    applied = {"retired": retired, "dropped": dropped, "settled": settled, "round": n}
    esc["applied"] = applied
    return applied


JUDGED_FAILS = frozenset({Outcome.FAILED, Outcome.CONTESTED, Outcome.DISPUTE, Outcome.INVALID})


def round_stall_detail(reg: Registry, m: dict, outcomes: Dict[str, dict]) -> Optional[dict]:
    """The escalation detail for a ROUND_STALL raised on the ingest of manifest m's FAIL verdict, or None when the
    build was not an in-round cycle, the round is under the ceiling, the verdict judged nothing against an item (a
    STALE-only or unjudged verdict is no cycle of the loop), a ROUND_STALL for the round is open, or one was already
    raised for this build (one card per build, as EXIT_STALL counts once per build: pyreview Phase A Correctness)."""
    n, cycle = m.get("round"), m.get("cycle")
    if n is None or not cycle or fs.round_cycles(reg.flow, n) < fs.ROUND_STALL_AT:
        return None
    if not any(o.get("outcome") in JUDGED_FAILS for o in outcomes.values()):
        return None
    for e in reg.flow.get("escalations", []):
        if e["kind"] != EscalationKind.ROUND_STALL or e.get("round") != n:
            continue
        if e.get("status") == fs.ESC_OPEN or m.get("build") in (e.get("builds") or []):
            return None
    rnd = fl.round_record(reg, n)
    return {"round": n, "phase": m.get("phase"), "cycles": int(rnd.get("cycles") or 0),
            "builds": [b.get("build") for b in rnd.get("cycle_builds") or []],
            "failed": active_round_items(reg, n, fs.failed(reg.flow)),
            "contested": round_items(reg, n, fl.contested_live(reg))}


__all__ = ["lineage_chain", "lineage_fails", "round_cycle_record", "render_round_cycle_record", "retire_remaining",
           "round_stall_detail", "round_items", "active_round_items"]
