#!/usr/bin/env python3
"""evidence_use.py -- the point of use (plan 0003 D1, Phase B).

The methodology attaches its grounding duties (no-fabrication, linchpin-triangulation, no-single-source-anchor) to
what the deliverable rests on, not to exploration prose. This module names that set once for every consumer: the
FINDING, EXIT and CRITIC builds, the closed-phase guard, the CRITIC brief, `report`, `verify-doc` and the named gaps
of a phase closed by decision.

  point of use = every active finding, its supports and againsts, every frozen territory's backing (COVERED claims,
                 BOUNDARY leads and their absence claims), and the premises of any claim among these, transitively.

An active claim, lead or ask outside it that no witness has locked is an *unwitnessed exploration item*: expected
under D1, listed by id and count, never cited by the deliverable.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set

import evidence_flow_state as fs
from evidence_flow_state import id_order
from evidence_io import Refused
from evidence_schema import STATUS_ACTIVE, is_locked
from evidence_store import Registry

Use = Dict[str, List[str]]          # item id -> why it is at the point of use ("F3 support", "3A backing", ...)


def _add(use: Use, iid: Optional[str], why: str) -> None:
    if iid:
        use.setdefault(iid, []).append(why)


def _merge(use: Use, other: Use) -> None:
    for iid, whys in other.items():
        use.setdefault(iid, []).extend(whys)


def with_premises(reg: Registry, use: Use) -> Use:
    """Extend `use` in place with the premises of every claim in it, transitively (premises always name earlier
    claims), and return it."""
    frontier = [iid for iid in use if iid in reg.claims]
    while frontier:
        nxt = []
        for cid in frontier:
            for p in reg.claims[cid].get("premises") or []:
                if p not in use:
                    nxt.append(p)
                _add(use, p, f"premise of {cid}")
        frontier = [p for p in dict.fromkeys(nxt) if p in reg.claims]
    return use


def finding_use(reg: Registry, fid: str) -> Use:
    """One finding's point of use: the finding, its supports and againsts, their premises."""
    f = reg.get_finding(fid)
    use: Use = {}
    _add(use, fid, "finding")
    for cid in f.get("supports", []):
        _add(use, cid, f"{fid} support")
    for cid in f.get("against", []):
        _add(use, cid, f"{fid} against")
    return with_premises(reg, use)


def backing_use(reg: Registry, phase: str) -> Use:
    """A phase's frozen territory backing (empty before exit #1) and the premises of its claims."""
    use: Use = {}
    t = fs.territory(reg.flow, phase)
    for label, th in sorted((t["threads"] if t else {}).items()):
        for iid in fs.thread_backing(th):
            _add(use, iid, f"{phase} backing {label[:40]}")
    return with_premises(reg, use)


def point_of_use(reg: Registry) -> Use:
    """Every item the deliverable rests on (module docstring), with why."""
    use: Use = {}
    for fid, f in sorted(reg.findings.items(), key=lambda kv: id_order(kv[0])):
        if f.get("status") == STATUS_ACTIVE:
            _merge(use, finding_use(reg, fid))
    for phase in sorted(reg.flow.get("territory") or {}):
        _merge(use, backing_use(reg, phase))
    return use


def _active(reg: Registry, iid: str) -> Optional[dict]:
    _, item = reg.find_item(iid)
    return item if item is not None and item.get("status") == STATUS_ACTIVE else None


def unlocked_at_use(reg: Registry, use: Use) -> List[str]:
    """The active items at the point of use that no witness has locked at their current hash."""
    return sorted((iid for iid in use if (it := _active(reg, iid)) is not None and not is_locked(it)), key=id_order)


def flagged_at_use(reg: Registry, use: Use) -> List[str]:
    """The active claims at the point of use carrying an unanswered `premise_moved` flag (T-0003-a-9, user decision
    2026-10-29: a judging exit and the CRITIC refuse on them; `claim affirm` or a regrade answers the flag)."""
    return sorted((iid for iid in use if iid in reg.claims and (it := _active(reg, iid)) is not None
                   and it.get("premise_moved")), key=id_order)


def refuse_flagged(reg: Registry, what: str, use: Optional[Use] = None) -> None:
    """T-0003-a-9 (user decision 2026-10-29, "Refuse at point of use"): a judging exit and the CRITIC refuse while a claim at
    the point of use carries an unanswered `premise_moved` flag; a flagged claim nothing uses is only listed."""
    use = point_of_use(reg) if use is None else use
    flagged = flagged_at_use(reg, use)
    if flagged:
        raise Refused(f"{flagged} are at the point of use ({'; '.join(use[c][0] for c in flagged[:8])}) and a premise "
                      f"of each was regraded since it was judged; `claim affirm C<n>` (the grade still holds) or "
                      f"`claim grade C<n> G --unlock` before {what}")


def _settling(reg: Registry) -> Set[str]:
    """Items a witness judged against and that await a remediation or a live tiebreak: not exploration gaps. A
    CONTESTED entry whose item was edited since is moot (`evidence_flow.contested_live`) and counts as unwitnessed."""
    live = {iid for iid, rec in fs.contested(reg.flow).items()
            if (it := _active(reg, iid)) is not None and it["hash"] == rec.get("hash")}
    return set(fs.failed(reg.flow)) | live


def unwitnessed_exploration(reg: Registry, use: Optional[Use] = None) -> List[str]:
    """Active claims, leads and asks outside the point of use that no witness has locked and that are not awaiting a
    remediation or a tiebreak (those were witnessed and are being settled): D1 expects them, lists them, and the
    deliverable never cites them."""
    use = point_of_use(reg) if use is None else use
    settling = _settling(reg)
    return sorted((iid for kind in ("claim", "lead", "ask") for iid, it in reg.item_map(kind).items()
                   if iid not in use and iid not in settling and it.get("status") == STATUS_ACTIVE and not is_locked(it)),
                  key=id_order)


def named_gap_items(reg: Registry) -> Set[str]:
    """The items a phase closed by the user's decision carries as named gaps (its remediation items and the point-of-use
    items no witness locked), while they are exactly as that decision saw them: the gaps record their hashes at the close
    (pyreview Phase B S1), so an item edited since is no longer exempt and the CRITIC refuses it until a witness judges
    the new content. A gaps record from before Phase B carries no hashes and exempts nothing."""
    out: Set[str] = set()
    for rec in (reg.flow.get("phases") or {}).values():
        closed = rec.get("closed") or {}
        if rec.get("status") != fs.PHASE_CLOSED or closed.get("by") != "decision":
            continue
        for iid, h in ((closed.get("gaps") or {}).get("hashes") or {}).items():
            _, item = reg.find_item(iid)
            if item is not None and item.get("hash") == h:
                out.add(iid)
    return out


def use_summary(reg: Registry, use: Optional[Use] = None) -> dict:
    """The point-of-use block `flow status` and the Accountability Record both print (pyreview Phase B A7)."""
    use = point_of_use(reg) if use is None else use
    return {"items": len(use), "unlocked": unlocked_at_use(reg, use), "premise_moved": flagged_at_use(reg, use)}


def ids_by_key(reg: Registry, ids: Iterable[str]) -> Dict[str, Set[str]]:
    """Item ids grouped by manifest scope key (claims, asks, leads, findings); unknown ids are dropped."""
    out: Dict[str, Set[str]] = {key: set() for _, key in fs.SCOPE_KEYS}
    for iid in ids:
        kind, item = reg.find_item(iid)
        if item is not None:
            out[fs.SCOPE_KEY_OF[kind]].add(iid)
    return out
