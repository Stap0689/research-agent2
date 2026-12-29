#!/usr/bin/env python3
"""evidence_sample.py -- a round's calibration sample shard (plan 0003 B2).

One stratified shard of at most SAMPLE_SIZE items out of a round's witnessable scope, deterministic from the round:
the seed is `evidence_flow.sample_seed` (the notebook, the round number and the round's open time; a 16-char prefix is
stamped on the manifest and shown by `flow status`), so a voided sample rebuilds to the same items and nothing the
actor does to the registry head moves the draw (pyreview Phase B S5):

  * the asks of the round are taken first (up to SAMPLE_SIZE): each card carries the recorded bidirectional eval
    (B1), which only a witness reads;
  * the other items are grouped into strata (claims by kind and grade, leads by disposition) and taken round-robin,
    one per stratum per pass, strata with the best-ranked head first;
  * within a stratum, items at the point of use (cited by a finding, a territory thread or a lead) rank first,
    INFERENCE/SYNTHESIS claims next, then the rest, ties broken by sha256(seed + id).

Findings are never sampled: a FINDING manifest judges each one with its supports (B3).

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import hashlib
from typing import Dict, List, Optional, Set, Tuple

import evidence_flow_state as fs
import evidence_use as uz
from evidence_schema import PREMISE_KINDS
from evidence_store import Registry

Scope = fs.Scope
Rank = Tuple[int, str]


def _stratum(reg: Registry, kind: str, iid: str) -> str:
    _, item = reg.find_item(iid)
    if kind == "claim":
        return f"claim {item.get('kind')} {item.get('grade')}"
    if kind == "lead":
        return f"lead {(item.get('disposition') or {}).get('kind')}"
    return kind


def _rank(reg: Registry, kind: str, iid: str, prefer: Set[str], seed: str) -> Rank:
    tie = hashlib.sha256(f"{seed}:{iid}".encode()).hexdigest()
    if iid in prefer:
        return 0, tie
    if kind == "claim" and reg.claims[iid].get("kind") in PREMISE_KINDS:
        return 1, tie
    return 2, tie


def prefer(reg: Registry, use: Optional[uz.Use] = None) -> Set[str]:
    """What a sample takes first within a stratum: the point of use and the absence claims leads are disposed on."""
    first = set(uz.point_of_use(reg) if use is None else use)
    disposed = {(ld.get("disposition") or {}).get("claim") for ld in reg.leads.values()}
    return first | (disposed - {None})


def select(reg: Registry, scope: Scope, seed: str, prefer: Set[str], size: Optional[int] = None) -> Tuple[Scope, dict]:
    """(the sample scope, its record {size, of, seed, strata: {stratum: [taken, available]}, asks}); `size` defaults
    to SAMPLE_SIZE, read at call time."""
    size = fs.SAMPLE_SIZE if size is None else size
    asks = sorted(scope.get("asks", {}), key=fs.id_order)
    strata: Dict[str, List[Tuple[Rank, str, str]]] = {}
    for kind, key in fs.SCOPE_KEYS:
        if kind in ("ask", "finding"):
            continue
        for iid in scope.get(key, {}):
            strata.setdefault(_stratum(reg, kind, iid), []).append((_rank(reg, kind, iid, prefer, seed), kind, iid))
    for items in strata.values():
        items.sort()
    taken: List[Tuple[str, str]] = [("ask", aid) for aid in asks[:size]]
    count = {name: 0 for name in strata}
    order = sorted(strata, key=lambda name: (strata[name][0][0], name))
    while len(taken) < size and any(count[n] < len(strata[n]) for n in order):
        for name in order:
            if len(taken) >= size:
                break
            if count[name] < len(strata[name]):
                _, kind, iid = strata[name][count[name]]
                taken.append((kind, iid))
                count[name] += 1
    out: Scope = fs.empty_scope()
    for kind, iid in taken:
        key = fs.SCOPE_KEY_OF[kind]
        out[key][iid] = scope[key][iid]
    for key in out:                                   # scope order as everywhere else: by id
        out[key] = dict(sorted(out[key].items(), key=lambda kv: fs.id_order(kv[0])))
    pool = sum(len(scope.get(key, {})) for kind, key in fs.SCOPE_KEYS if kind != "finding")
    record = {"size": len(taken), "of": pool, "seed": seed[:16],
              "strata": {name: [count[name], len(strata[name])] for name in sorted(strata)},
              "asks": len(asks[:size])}
    return out, record
