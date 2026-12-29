#!/usr/bin/env python3
"""evidence_report.py -- `evidence.py report` (plan 0002 Phase B3).

Every count, tally and reconciliation line the 3C run typed by hand, computed from the registry:
claims by kind / grade / weakest segment tier, segments by tier, distinct sources cited and the
concentration table, absence records and undisposed hits, COUNT claims, computed finding tiers,
lead dispositions, per-ask coverage and per-round totals, plus the chain and corpus-pin state. Plan 0003 B: the
witness record (verdicts by role and result, each round's sample first-pass FAIL rate with a `--full` hint above
SAMPLE_HINT_RATE, the point of use and the unwitnessed exploration items) and the Accountability Record block the
deliverable carries, computed here and pasted, never typed.

  report (--notebook NB | --corpus DIR) [--round N] [--phase P] [--ask A] [--json]
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from typing import Dict, List, Optional

import evidence_flow_state as fs
import evidence_schema as sc
import evidence_store as st
import evidence_use as uz
from evidence_corpus import add_corpus_opts, corpus_root, load_corpus
from evidence_io import EXIT_OK, emit_json


def _select_claims(reg: st.Registry, round_no: Optional[int], phase: Optional[str], ask: Optional[str]) -> Dict[str, dict]:
    out = {}
    for cid, c in reg.claims.items():
        origin = c.get("origin") or {}
        if round_no is not None and c.get("round") != round_no:
            continue
        if phase is not None and origin.get("phase") != phase:
            continue
        if ask is not None and origin.get("ask") != ask:
            continue
        out[cid] = c
    return out


JUDGED_AGAINST = (fs.Outcome.FAILED, fs.Outcome.CONTESTED)
JUDGED = (fs.Outcome.LOCKED, fs.Outcome.PASS_RECORDED, fs.Outcome.UNGRADED) + JUDGED_AGAINST


def _sample_state(rec: dict, v: dict) -> str:
    """void, refused (the witness judged nothing), pending (no verdict yet) or judged."""
    if rec["status"] == fs.VOID:
        return "void"
    if not v:
        return "pending"
    return "refused" if v.get("refused") else "judged"


def _judged(outcomes: List[str]) -> dict:
    """Items judged, items judged against (FAILED or CONTESTED) and the rate, over a list of outcome names."""
    judged = sum(1 for o in outcomes if o in JUDGED)
    against = sum(1 for o in outcomes if o in JUDGED_AGAINST)
    return {"judged": judged, "against": against, "rate": round(against / judged, 4) if judged else None}


def _samples(reg: st.Registry) -> List[dict]:
    """Each round sample's first-pass FAIL rate (plan 0003 B2): FAILED or CONTESTED items over the items judged, with
    the STALE count (items edited under the witness) shown apart; VOID and refused samples are named as such, not left
    "pending" (pyreview Phase B C8, S5)."""
    out = []
    for sha, rec in fs.sample_manifests(reg.flow):
        m = rec["manifest"]
        v = reg.flow["verdicts"].get(rec.get("verdict") or "") or {}
        outcomes = [o.get("outcome") for o in (v.get("outcomes") or {}).values()]
        tally = _judged(outcomes)
        out.append({"round": m.get("round"), "manifest": sha[:12], "status": rec["status"], "verdict": v.get("id"),
                    "state": _sample_state(rec, v), "size": m["sample"].get("size"), "of": m["sample"].get("of"),
                    **tally, "stale": sum(1 for o in outcomes if o == fs.Outcome.STALE),
                    "hint": tally["rate"] is not None and tally["rate"] > fs.SAMPLE_HINT_RATE})
    return out


def _unsampled(reg: st.Registry) -> List[int]:
    """Closed rounds with no ROUND build at all (pyreview Phase B S3): the record names them, the flow refuses on them."""
    return sorted(int(k) for k, r in reg.flow["rounds"].items()
                  if r["status"] == fs.ROUND_CLOSED and not fs.round_builds(reg.flow, int(k)))


def _run_tally(verdicts: List[dict]) -> dict:
    """Runs and subagent tokens over a set of verdicts: the tokens of the runs whose transcript carried usage, and how
    many carried none (a G1 verdict, or a witness whose records had no usage fields)."""
    known = [v["subagent_tokens"] for v in verdicts if isinstance(v.get("subagent_tokens"), int)]
    return {"runs": len(verdicts), "tokens": sum(known), "tokens_unknown": len(verdicts) - len(known)}


def _runs(verdicts: List[dict]) -> dict:
    """Runs and tokens in total and by role, phase and round (plan 0003 C5): the 0009 section 1 table, computed."""
    def by(key: str) -> Dict[str, dict]:
        groups: Dict[str, List[dict]] = defaultdict(list)
        for v in verdicts:
            groups[str(v.get(key))].append(v)
        return {k: _run_tally(vs) for k, vs in sorted(groups.items(), key=lambda kv: (len(kv[0]), kv[0]))}
    return {"total": _run_tally(verdicts), "by_role": by("role"), "by_phase": by("phase"), "by_round": by("round")}


def _jobs(reg: st.Registry) -> dict:
    """The worker jobs (plan 0006 C3): runs and tokens in total, by role and by phase (`_run_tally`, as for verdicts),
    each role's results (applied / partial / refused) and the rows or entries its jobs rejected."""
    jobs = [j for _, j in fs.jobs_in_order(reg.flow)]

    def by(key: str) -> Dict[str, dict]:
        groups: Dict[str, List[dict]] = defaultdict(list)
        for j in jobs:
            groups[str(j.get(key))].append(j)
        return {k: dict(_run_tally(js), **_results(js)) for k, js in sorted(groups.items(), key=lambda kv: (len(kv[0]), kv[0]))}
    return {"total": dict(_run_tally(jobs), **_results(jobs)), "by_role": by("role"), "by_phase": by("phase")}


def _results(jobs: List[dict]) -> dict:
    """How a set of jobs ended, and how many rows or entries the recorder rejected across them."""
    return {"applied": sum(1 for j in jobs if j.get("result") == fs.JOB_APPLIED),
            "partial": sum(1 for j in jobs if j.get("result") == fs.JOB_PARTIAL),
            "refused": sum(1 for j in jobs if j.get("result") == fs.JOB_REFUSED),
            "rejected": sum(len(j.get("rejected") or []) for j in jobs)}


def _judgments(reg: st.Registry) -> dict:
    """Who made every judgment event (plan 0006 C3, R6: counted, never blocked): the `JUDGMENT_OPS` events of the
    chain, split by their `by`: a worker job that exists (`worker J<n>`), a recorded decision (`decision E<n>`), or none
    (the actor's own judgment, the number G5 drives to 0). A `by` naming a worker job the registry does not hold is
    foreign provenance, listed and counted as the actor's."""
    jobs = fs.jobs(reg.flow)
    by_op: Dict[str, Counter] = defaultdict(Counter)
    foreign: List[dict] = []
    totals: Counter = Counter()
    for ev in reg.data["events"]:
        op = ev.get("op")
        if op not in fs.JUDGMENT_OPS:
            continue
        by = str((ev.get("detail") or {}).get("by") or "")
        if by.startswith(fs.BY_WORKER) and by[len(fs.BY_WORKER):] in jobs:
            who = "worker"
        elif by.startswith(fs.BY_DECISION):
            who = "decision"
        else:
            who = "actor"
            if by:
                foreign.append({"event": ev.get("seq"), "op": op, "by": by, "id": (ev.get("detail") or {}).get("id")})
        by_op[op][who] += 1
        totals[who] += 1
    return {"events": sum(totals.values()), "actor_typed": totals["actor"], "worker": totals["worker"],
            "decision": totals["decision"], "by_op": {op: dict(c) for op, c in sorted(by_op.items())}, "foreign_by": foreign}


def _remediation_share(reg: st.Registry) -> Dict[str, dict]:
    """Per phase (and `all`): the tokens spent fixing what a witness FAILed (REMEDIATION witnesses plus REMEDIATE worker
    jobs) over every witness and worker token of the phase (plan 0006 C3; G4: 49% of 3A's 802,935). Runs without usage
    count nothing, as `_run_tally` counts them."""
    rows: Dict[str, dict] = defaultdict(lambda: {"remediation_witness_tokens": 0, "remediate_job_tokens": 0, "tokens": 0,
                                                "remediation_runs": 0, "runs": 0})
    for _, v in fs.verdicts_in_order(reg.flow):
        t = v.get("subagent_tokens") if isinstance(v.get("subagent_tokens"), int) else 0
        for key in (str(v.get("phase")), "all"):
            r = rows[key]
            r["tokens"] += t
            r["runs"] += 1
            if v.get("role") == fs.Role.REMEDIATION:
                r["remediation_witness_tokens"] += t
                r["remediation_runs"] += 1
    for _, j in fs.jobs_in_order(reg.flow):
        t = j.get("subagent_tokens") if isinstance(j.get("subagent_tokens"), int) else 0
        for key in (str(j.get("phase")), "all"):
            r = rows[key]
            r["tokens"] += t
            r["runs"] += 1
            if j.get("role") == fs.Role.REMEDIATE:
                r["remediate_job_tokens"] += t
                r["remediation_runs"] += 1
    out = {}
    for key, r in sorted(rows.items()):
        rem = r["remediation_witness_tokens"] + r["remediate_job_tokens"]
        out[key] = dict(r, remediation_tokens=rem, share=round(rem / r["tokens"], 4) if r["tokens"] else None)
    return out


def _first_pass_builds(reg: st.Registry, n: int) -> List[str]:
    """The build ids of round n's first-pass ROUND judging: the cycle-0 builds (the sample and the first full build)
    when the manifests carry a cycle number (plan 0003 A9), else the round's earliest build (a registry from before A:
    G1's first shards)."""
    recs = [rec for rec in reg.flow["manifests"].values()
            if rec["manifest"].get("role") == fs.Role.ROUND and rec["manifest"].get("round") == n and rec["status"] != fs.VOID]
    if not recs:
        return []
    if any("cycle" in rec["manifest"] for rec in recs):
        return sorted({rec["manifest"]["build"] for rec in recs if not rec["manifest"].get("cycle")})
    earliest = min(recs, key=lambda rec: rec.get("built_at") or "")
    return [earliest["manifest"]["build"]]


def _build_of(reg: st.Registry, verdict: dict) -> Optional[str]:
    """The build id of the manifest a verdict judged."""
    rec = reg.flow["manifests"].get(verdict.get("manifest")) or {}
    return (rec.get("manifest") or {}).get("build")


def _first_pass(reg: st.Registry) -> List[dict]:
    """Each round's first-pass FAIL rate (plan 0003 C5; the registry's outcomes give R1 10/109, R2 18/157, R3 16/132 on
    G1, where the 0009 hand table said 10/110, 18/160, 17/132): the items judged by the round's first-pass builds and
    those judged against (FAILED or CONTESTED), with the runs and tokens those builds cost."""
    out = []
    for key, rnd in sorted(reg.flow["rounds"].items(), key=lambda kv: int(kv[0])):
        n = int(key)
        builds = set(_first_pass_builds(reg, n))
        verdicts = [v for _, v in fs.verdicts_in_order(reg.flow) if _build_of(reg, v) in builds]
        outcomes = [o.get("outcome") for v in verdicts for o in (v.get("outcomes") or {}).values()]
        out.append({"round": n, "phase": rnd.get("phase"), "builds": len(builds), **_run_tally(verdicts),
                    **_judged(outcomes)})
    return out


def _locked_then_failed(reg: st.Registry) -> dict:
    """Items a witness locked and a later witness FAILed or contested (plan 0003 C5; G1: C314, C378, C389 through the
    premise cascade), with where each stands now. A FAIL disarms the item: only a fresh LOCKED re-arms it, so an item
    FAILed twice before any re-lock counts once (pyreview Phase C)."""
    state: Dict[str, str] = {}
    hits: List[dict] = []
    for vid, v in fs.verdicts_in_order(reg.flow):
        for iid, o in (v.get("outcomes") or {}).items():
            outcome = o.get("outcome")
            if outcome in JUDGED_AGAINST and state.get(iid):
                hits.append({"id": iid, "locked_by": state.pop(iid), "failed_by": vid, "outcome": outcome})
            if outcome == fs.Outcome.LOCKED:
                state[iid] = vid
    for h in hits:
        _, item = reg.find_item(h["id"])
        h["now"] = ("RETIRED" if item is None or item.get("status") != sc.STATUS_ACTIVE else
                    "LOCKED" if sc.is_locked(item) else "UNLOCKED")
    return {"count": len(hits), "items": hits}


def _lineages(reg: st.Registry, verdicts: List[dict], first_pass: List[dict]) -> dict:
    """The longest lineage (generations above the youngest item), the lineage with the most REMEDIATION FAILs (its
    root and count), and remediation runs per first-pass FAIL (plan 0003 C5; G1: 7 generations, 6 FAILs on C60's)."""
    pred = {iid: ((it.get("lineage") or {}).get("predecessors") or []) for kind in ("claim", "lead")
            for iid, it in reg.item_map(kind).items()}

    def root(iid: str) -> str:
        seen = set()
        while pred.get(iid) and iid not in seen:
            seen.add(iid)
            iid = sorted(pred[iid], key=fs.id_order)[0]
        return iid
    fails: Counter = Counter()
    for v in verdicts:
        if v.get("role") != fs.Role.REMEDIATION:
            continue
        for iid, o in (v.get("outcomes") or {}).items():
            if o.get("outcome") == fs.Outcome.FAILED and iid in pred:
                fails[root(iid)] += 1
    # ties by id order (C9 before C116), never by raw string
    longest = max(((len(_ancestry(pred, iid)), fs.id_order(iid), iid) for iid in pred), default=(0, None, None))
    most = fails.most_common(1)[0] if fails else (None, 0)
    remediation_runs = sum(1 for v in verdicts if v.get("role") == fs.Role.REMEDIATION)
    first_fails = sum(r["against"] for r in first_pass)
    return {"longest": {"generations": longest[0], "id": longest[2]},
            "most_remediation_fails": {"root": most[0], "fails": most[1]},
            "remediation_runs": remediation_runs, "first_pass_fails": first_fails,
            "remediation_runs_per_first_pass_fail": round(remediation_runs / first_fails, 3) if first_fails else None}


def _ancestry(pred: Dict[str, List[str]], iid: str) -> List[str]:
    out: List[str] = []
    frontier = [iid]
    while frontier:
        nxt = [p for anc in frontier for p in pred.get(anc, []) if p not in out and p != iid]
        out.extend(dict.fromkeys(nxt))
        frontier = nxt
    return out


def witness_record(reg: st.Registry) -> dict:
    """Everything the Accountability Record states about the witnesses, computed from the flow block: verdicts by role
    and result, runs and tokens (plan 0003 C5), each round's sample and first-pass FAIL rate, the point of use, the
    unwitnessed exploration items, locked-then-failed items, lineages, escalations, the STEER and BUDGET_ALARM decisions,
    the infrastructure stops and the witnesses released by decision (plan 0004 R5), the certificate."""
    verdicts = [v for _, v in fs.verdicts_in_order(reg.flow)]
    use = uz.point_of_use(reg)
    unwitnessed = uz.unwitnessed_exploration(reg, use)
    locked = sum(1 for kind, _ in sc.ITEM_KINDS for it in reg.item_map(kind).values()
                 if it.get("status") == sc.STATUS_ACTIVE and sc.is_locked(it))
    first_pass = _first_pass(reg)
    return {"verdicts": len(verdicts),
            "by_role": {role: dict(Counter(v["result"] for v in verdicts if v.get("role") == role))
                        for role in sorted({v.get("role") for v in verdicts})},
            "refused": sum(1 for v in verdicts if v.get("refused")),
            "runs": _runs(verdicts), "first_pass": first_pass,
            "samples": _samples(reg), "unsampled_rounds": _unsampled(reg), "locked_items": locked,
            "point_of_use": uz.use_summary(reg, use),
            "unwitnessed": {"count": len(unwitnessed), "ids": unwitnessed},
            "locked_then_failed": _locked_then_failed(reg), "lineages": _lineages(reg, verdicts, first_pass),
            "escalations": dict(Counter(e["kind"] for e in reg.flow.get("escalations", []))),
            # Plan 0004 R5: every STEER and BUDGET_ALARM decision, and every witness the infrastructure killed.
            "steering": [{"id": e["id"], "kind": e["kind"], "decision": e.get("decision") or "OPEN"}
                         for e in reg.flow.get("escalations", []) if e["kind"] in fs.STEERING_KINDS],
            "infra_stops": [{"manifest": sha[:12], "agent": d.get("agent"), "by": d.get("by")}
                            for sha, rec in reg.flow["manifests"].items() for d in fs.died(rec)
                            if fs.death_cause(d) == fs.DEATH_INFRA],
            "released": [{"manifest": sha[:12], "agent": d.get("agent"), "by": d.get("by")}
                         for sha, rec in reg.flow["manifests"].items() for d in fs.died(rec)
                         if fs.death_cause(d) == fs.DEATH_RELEASED],
            "certified": fs.certificate_stands(reg.data, reg.items_sha()),
            "terminated": bool(reg.flow.get("terminated")),
            # Plan 0005 A5 / A6 / A7: the witness model, every exit attempt, and the phase reopens.
            "contract_by_effect": _contract_by_effect(reg), "witness_model": fs.witness_models(reg.flow),
            "exit_attempts": _exit_attempts(reg), "reopens": _reopens(reg),
            # Plan 0006 C3: the worker jobs, who made every judgment, and the share of spend that went to fixing FAILs.
            "orchestrator_never_judges": _plan_0006(reg), "jobs": _jobs(reg), "judgments": _judgments(reg),
            "remediation_share": _remediation_share(reg)}


def _plan_0006(reg: st.Registry) -> bool:
    """Whether the registry carries plan 0006 state (a worker job, or a judgment event with provenance): the record
    prints the jobs, judgments and remediation-share lines only then, so a deliverable verified before plan 0006 still
    verifies (the `contract_by_effect` pattern)."""
    return bool(fs.jobs(reg.flow)) or any((ev.get("detail") or {}).get("by") for ev in reg.data["events"]
                                           if ev.get("op") in fs.JUDGMENT_OPS)


def _contract_by_effect(reg: st.Registry) -> bool:
    """Whether the registry carries plan 0005 state (a proof-of-read verdict, a witness model pin, an actor reopen):
    the record prints the plan 0005 lines only then, so a deliverable verified before plan 0005 still verifies."""
    return bool(fs.witness_model(reg.flow) or any("proof_of_read" in v for v in reg.flow["verdicts"].values())
                or _reopens(reg)["actor"])


def _refusal_class(v: dict) -> str:
    """What a refused exit verdict was refused for, quote-free, from the class ingest recorded (`refused_class`, never
    parsed from wording): the proof of read with its page counts, the model, or procedure (also every verdict
    ingested before plan 0005)."""
    cls, p = v.get("refused_class"), v.get("proof_of_read")
    if cls == "proof of read" and p:
        total = p["pages_total"][0] if len(p["pages_total"]) == 1 else "unknown"
        return f"proof of read: pages {_plain(p['pages_seen'])} of {total}"
    return "model" if cls == "model" else "procedure"


def _exit_attempts(reg: st.Registry) -> List[dict]:
    """Every exit build of every phase in verdict order (attempt n of its phase), each verdict as it stands (refused
    with its class, or judged with its thread FAILs; a refused witness judged nothing, so no thread of it is shown),
    whether the build closed the phase, and, for a closing judging build, how many earlier attempts on the same
    territory version were refused or FAILed (plan 0005 A6: a single lenient judge closing a phase is visible)."""
    builds: Dict[tuple, dict] = {}
    for vid, v in fs.verdicts_in_order(reg.flow):
        if v.get("role") != fs.Role.EXIT:
            continue
        m = reg.flow["manifests"][v["manifest"]]["manifest"]
        key = (v.get("phase"), m.get("build"))
        if key not in builds:
            n = sum(1 for k in builds if k[0] == v.get("phase")) + 1
            builds[key] = {"phase": v.get("phase"), "attempt": n, "build": m.get("build"), "verdicts": [],
                           "version": (m.get("territory") or {}).get("version"), "judging": m.get("territory") is not None}
        failed = sorted(label for label, o in (v.get("threads") or {}).items() if o.get("outcome") not in ("PASS", "PINNED"))
        builds[key]["verdicts"].append({"id": vid, "result": v["result"], "refused": bool(v.get("refused")),
                                        "class": _refusal_class(v) if v.get("refused") else None, "threads_failed": failed})
    out = list(builds.values())
    for b in out:
        rec = fs.phase_record(reg.flow, b["phase"])
        closures = [rec.get("closed") or {}] + [r.get("was") or {} for r in fs.phase_reopens(rec)]
        b["closed"] = any(c.get("by") == "exit" and c.get("build") == b["build"] for c in closures)   # then or since
    for b in out:
        b["contested_before"] = _contested_before(out, b) if b["closed"] and b["judging"] else 0
    return out


def _contested_before(out: List[dict], b: dict) -> int:
    """The judging attempts of b's phase since its previous closing build (any territory version, a reopen and a new
    version included) with a refused or FAILed verdict: what a closing build's single judge came after."""
    prior = [e for e in out if e["phase"] == b["phase"] and e["attempt"] < b["attempt"]]
    since = max((e["attempt"] for e in prior if e["closed"]), default=0)
    return sum(1 for e in prior if e["attempt"] > since and e["judging"]
               and any(x["refused"] or x["result"] == "FAIL" for x in e["verdicts"]))


def _reopens(reg: st.Registry) -> dict:
    """Phase reopens (plan 0005 A7): by the actor's `phase reopen` (with the closure it undid and its reason, as risk R4
    says the record prints them), and by a lock release (`reopen_phases_for`)."""
    actor, release = [], []
    for phase, rec in sorted((reg.flow.get("phases") or {}).items()):
        for r in fs.phase_reopens(rec):
            if r["kind"] != fs.REOPEN_ACTOR:
                release.append(phase)
                continue
            was = r.get("was") or {}
            undid = f"exit build {was.get('build')}" if was.get("by") == "exit" else f"decision {was.get('escalation')}"
            actor.append(f"{phase} (was closed by {undid}; reason {_unquoted(' '.join(str(r.get('reason')).split()))[:80]})")
    return {"actor": actor, "lock_release": release}


def _exit_line(b: dict) -> str:
    parts = []
    for x in b["verdicts"]:
        if x["refused"]:
            parts.append(f"{x['id']} refused ({x['class']})")
        else:
            parts.append(f"{x['id']} {x['result']}" + (f" threads FAIL {_unquoted(_plain(x['threads_failed']))}"
                                                       if x["threads_failed"] else ""))
    tail = ", closed" if b["closed"] else ""
    if b["contested_before"]:
        n = b["contested_before"]
        tail += f"; single judge after {n} refused or failed attempt{'s' if n > 1 else ''}"
    kind = "judging" if b["judging"] else "mapping"
    return f"- exit {b['phase']} attempt {b['attempt']} ({kind}): " + "; ".join(parts) + tail


def _unquoted(text: str) -> str:
    return "".join(ch for ch in text if ch not in "\"'`\u2018\u2019\u201c\u201d")


def _corpus_section(reg: st.Registry) -> dict:
    pin = reg.corpus_pin
    return {"version": pin.get("version"), "count": pin.get("count"),
            "roles": dict(Counter(pin.get("roles", {}).values())),
            "manifest_sha256": pin.get("manifest_sha256"), "stable_content_sha": pin.get("stable_content_sha")}


def _claims_section(claims: Dict[str, dict], active: Dict[str, dict]) -> dict:
    segments = [s for c in active.values() for s in c.get("segments", [])]
    return {
        "total": len(claims), "active": len(active), "retired": len(claims) - len(active),
        "by_kind": dict(Counter(c["kind"] for c in active.values())),
        "by_grade": dict(Counter(c["grade"] for c in active.values())),
        "by_weakest_tier": dict(Counter(sc.weakest_tier(c) or "none" for c in active.values())),
        "pending": sum(1 for c in active.values() if c["grade"] == sc.Grade.PENDING),
        "with_gaps": sum(1 for c in active.values() if c.get("gaps")),
        "segments": {"total": len(segments), "by_tier": dict(Counter(s["tier"] for s in segments)),
                     "case_exact": sum(1 for s in segments if s.get("case_exact"))},
        "retired_reasons": dict(Counter((c.get("retired") or {}).get("reason") for c in claims.values()
                                        if c.get("status") == sc.STATUS_RETIRED)),
    }


def _sources_section(active: Dict[str, dict]) -> dict:
    """Distinct sources cited and the concentration table (one count per claim per source)."""
    by_sid: Counter = Counter()
    for c in active.values():
        sids = {s["sid"] for s in c.get("segments", [])} or ({c["attributed_sid"]} if c.get("attributed_sid") else set())
        for sid in sids:
            by_sid[sid] += 1
    total_cites = sum(by_sid.values())
    concentration = [{"sid": sid, "claims": n, "share": round(n / total_cites, 4) if total_cites else 0.0}
                     for sid, n in by_sid.most_common()]
    return {"cited": len(by_sid), "citations": total_cites, "concentration": concentration,
            "max_share": concentration[0]["share"] if concentration else 0.0}


def _absences_section(active: Dict[str, dict]) -> dict:
    absences = [c for c in active.values() if c.get("absence")]
    return {"records": len(absences),
            "by_result": dict(Counter(c["absence"]["result"] for c in absences)),
            "hits_total": sum(c["absence"]["totals"]["hits"] for c in absences),
            "undisposed_hits": sum(1 for c in absences for h in c["absence"]["hits"]
                                   if h["key"] not in c["absence"].get("dispositions", {})),
            "absence_claims_without_record": sum(1 for c in active.values()
                                                 if c["kind"] == sc.ClaimKind.ABSENCE and not c.get("absence"))}


def _count_rows(active: Dict[str, dict]) -> List[dict]:
    return [{"id": c["id"], "needle": c["count"]["needle"], "mode": c["count"]["mode"], "total": c["count"]["total"],
             "whole_word_total": c["count"]["whole_word_total"], "sources_with_hits": c["count"]["sources_with_hits"],
             "scope": c["count"]["scope"]} for c in active.values() if c.get("count")]


def _findings_section(reg: st.Registry, claim_ids: Optional[set]) -> dict:
    """Every finding (or, with `claim_ids`, every finding touching those claims) with its computed tier."""
    findings = []
    for f in reg.findings.values():
        if claim_ids is not None and not (set(f.get("supports", [])) | set(f.get("against", []))) & claim_ids:
            continue
        tier, detail = reg.finding_tier(f)
        findings.append({"id": f["id"], "kind": f["kind"], "tier": str(tier), "groups": detail["groups"],
                         "supported": detail["supported"], "pending": detail["pending"],
                         "retired_supports": detail["retired_supports"], "against": detail["against"],
                         "load_bearing": bool(f.get("load_bearing")), "cap": f.get("cap"), "text": f["text"]})
    return {"total": len(findings), "by_kind": dict(Counter(f["kind"] for f in findings)),
            "by_tier": dict(Counter(f["tier"] for f in findings)),
            "load_bearing": sum(1 for f in findings if f["load_bearing"]),
            "with_retired_supports": sum(1 for f in findings if f["retired_supports"]),
            "with_pending_supports": sum(1 for f in findings if f["pending"]),
            "items": findings}


def _leads_section(leads: List[dict]) -> dict:
    def kind(ld: dict) -> Optional[str]:
        return (ld.get("disposition") or {}).get("kind")
    return {"total": len(leads), "by_disposition": dict(Counter(kind(ld) for ld in leads)),
            "open_ids": [ld["id"] for ld in leads if kind(ld) == sc.LeadDisposition.OPEN],
            "deferred_ids": [ld["id"] for ld in leads if kind(ld) == sc.LeadDisposition.DEFERRED]}


def _asks_section(active: Dict[str, dict]) -> Dict[str, dict]:
    """Per ask: active claims, their grades and the answer sentences they cite (informational since plan 0003 B1)."""
    asks: Dict[str, dict] = defaultdict(lambda: {"claims": 0, "by_grade": Counter(), "sentences_covered": set()})
    for c in active.values():
        row = asks[str((c.get("origin") or {}).get("ask") or "unassigned")]
        row["claims"] += 1
        row["by_grade"][c["grade"]] += 1
        row["sentences_covered"].update((c.get("origin") or {}).get("sentences") or [])
    return {k: {"claims": v["claims"], "by_grade": dict(v["by_grade"]), "sentences_covered": sorted(v["sentences_covered"])}
            for k, v in sorted(asks.items())}


def _rounds_section(active: Dict[str, dict], leads: List[dict]) -> Dict[str, dict]:
    rounds: Dict[str, dict] = defaultdict(lambda: {"claims": 0, "leads": 0})
    for c in active.values():
        rounds[str(c.get("round"))]["claims"] += 1
    for ld in leads:
        rounds[str(ld.get("round"))]["leads"] += 1
    return dict(rounds)


def compute_report(reg: st.Registry, round_no: Optional[int] = None, phase: Optional[str] = None,
                   ask: Optional[str] = None) -> dict:
    """Every number in the report, derived from the registry; filters narrow the claim set (and the findings touching
    it, and the leads of the round). Assembled from one builder per section (T-0003-b-R4); the JSON shape is consumed
    by `print_report`, `render_evidence_set` and, through `accountability_lines`, by `verify_doc`."""
    claims = _select_claims(reg, round_no, phase, ask)
    filtered = round_no is not None or phase is not None or ask is not None
    active = {k: v for k, v in claims.items() if v.get("status") == sc.STATUS_ACTIVE}
    leads = [ld for ld in reg.leads.values() if round_no is None or ld.get("round") == round_no]
    return {
        "stamp": reg.stamp(),
        "filters": {"round": round_no, "phase": phase, "ask": ask},
        "corpus": _corpus_section(reg),
        "claims": _claims_section(claims, active),
        "sources": _sources_section(active),
        "absences": _absences_section(active),
        "counts": _count_rows(active),
        "findings": _findings_section(reg, set(claims) if filtered else None),
        "leads": _leads_section(leads),
        "asks": _asks_section(active),
        "rounds": _rounds_section(active, leads),
        "witness": witness_record(reg),
        # Integrity was verified at load (a failure refuses before any report); the chain is re-checked
        # because in-process mutations may have appended since.
        "integrity": {"chain_ok": not reg.verify_chain(), "problems": len(reg.integrity_problems or [])},
    }


def print_report(r: dict) -> None:
    s = r["stamp"]
    filters = r["filters"]
    scope = ", ".join(f"{k} {v}" for k, v in filters.items() if v is not None) or "whole registry"
    print(f"REPORT {s['notebook']} registry head {str(s['head'])[:12]} items {s['items_sha'][:12]} "
          f"corpus v{r['corpus']['version']} ({r['corpus']['count']} sources, roles {r['corpus']['roles']}) scope: {scope}")
    c = r["claims"]
    print(f"claims: {c['total']} ({c['active']} active, {c['retired']} retired {c['retired_reasons'] or ''}); "
          f"pending {c['pending']}; with gaps {c['with_gaps']}")
    print(f"  by kind {c['by_kind']}\n  by grade {c['by_grade']}\n  by weakest tier {c['by_weakest_tier']}")
    print(f"  segments {c['segments']['total']} by tier {c['segments']['by_tier']} case-exact {c['segments']['case_exact']}")
    src = r["sources"]
    print(f"sources: {src['cited']} cited, {src['citations']} citations, max share {src['max_share']:.1%}")
    for row in src["concentration"][:10]:
        print(f"  {row['sid'][:8]} {row['claims']} ({row['share']:.1%})")
    a = r["absences"]
    print(f"absences: {a['records']} records {a['by_result']}; hits {a['hits_total']} ({a['undisposed_hits']} undisposed); "
          f"ABSENCE claims without a record {a['absence_claims_without_record']}")
    for row in r["counts"]:
        print(f"count {row['id']} {row['needle']!r} {row['mode']} scope {row['scope'][:8]}: {row['total']} "
              f"(whole-word {row['whole_word_total']}) in {row['sources_with_hits']} sources")
    fd = r["findings"]
    print(f"findings: {fd['total']} by kind {fd['by_kind']} by tier {fd['by_tier']}; load-bearing {fd['load_bearing']}; "
          f"with retired supports {fd['with_retired_supports']}; with pending supports {fd['with_pending_supports']}")
    for item in fd["items"]:
        print(f"  {item['id']} {item['tier']} groups {len(item['groups'])} supported {item['supported']} "
              f"pending {item['pending']}{' LOAD-BEARING' if item['load_bearing'] else ''}: {item['text'][:90]!r}")
    ld = r["leads"]
    print(f"leads: {ld['total']} {ld['by_disposition']}; open {ld['open_ids']}; deferred {ld['deferred_ids']}")
    for ask, row in r["asks"].items():
        print(f"ask {ask}: {row['claims']} claims {row['by_grade']}; sentences covered {row['sentences_covered']}")
    print(f"rounds: {r['rounds']}")
    runs = r["witness"]["runs"]
    print(f"witness runs: {runs['total']['runs']} ({_tokens(runs['total'])}); by phase "
          + ", ".join(f"{p} {t['runs']}/{t['tokens']}" for p, t in runs["by_phase"].items()))
    for row in r["witness"]["first_pass"]:
        rate = f"{row['against']}/{row['judged']}" if row["judged"] else "none judged"
        print(f"  round {row['round']}: {row['runs']} runs {row['tokens']} tokens; first-pass FAILs {rate}"
              + (f" ({row['rate']:.1%})" if row["rate"] is not None else ""))
    jobs, jg = r["witness"]["jobs"], r["witness"]["judgments"]
    print(f"worker jobs: {jobs['total']['runs']} ({_tokens(jobs['total'])}; {jobs['total']['applied']} applied, "
          f"{jobs['total']['partial']} partial, {jobs['total']['refused']} refused); by role "
          + (", ".join(f"{role} {t['runs']}/{t['tokens']}" for role, t in jobs["by_role"].items()) or "none"))
    print(f"judgments: {jg['events']} events; actor-typed {jg['actor_typed']}, worker {jg['worker']}, decision "
          f"{jg['decision']}" + (f"; foreign provenance {len(jg['foreign_by'])}" if jg["foreign_by"] else ""))
    for key, row in r["witness"]["remediation_share"].items():
        share = f"{row['share']:.1%}" if row["share"] is not None else "n/a"
        print(f"  remediation share {key}: {share} ({row['remediation_tokens']} of {row['tokens']} tokens: REMEDIATION "
              f"witnesses {row['remediation_witness_tokens']}, REMEDIATE jobs {row['remediate_job_tokens']})")
    integrity = r["integrity"]
    print(f"integrity: chain {'OK' if integrity['chain_ok'] else 'BROKEN'}, {integrity['problems']} problem(s)")
    for line in accountability_lines(r):
        print(line)


def _plain(value: object) -> str:
    """Lists and dicts without quote characters: the block lives inside a deliverable that `verify-doc` scans for
    quotations, so a Python repr would fail its own gate (as evidence_render._tally)."""
    if isinstance(value, dict):
        return ", ".join(f"{k} {_plain(v)}" for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))) or "none"
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(x) for x in value) or "none"
    return str(value)


RECORD_HEAD = "ACCOUNTABILITY RECORD (computed by evidence.py report; paste as printed)"   # verify-doc finds the block by it


def accountability_lines(r: dict) -> List[str]:
    """The Accountability Record block (plan 0003 B5): pasted into the deliverable as printed, never typed; `verify-doc`
    recomputes it and fails a deliverable whose block is missing or edited (pyreview Phase B S2). No line carries a
    quote character."""
    w, s = r["witness"], r["stamp"]
    use = w["point_of_use"]
    lines = ["", RECORD_HEAD,
             f"- registry {s['notebook']} head {str(s['head'])[:12]} items {s['items_sha'][:12]}; chain "
             f"{'OK' if r['integrity']['chain_ok'] else 'BROKEN'}",
             f"- witness verdicts: {w['verdicts']} ({w['refused']} refused), by role and result: {_plain(w['by_role'])}",
             f"- point of use: {use['items']} items (findings, supports, againsts, territory backing, premises); "
             f"unlocked {_plain(use['unlocked'])}; premise moved {_plain(use['premise_moved'])}",
             f"- witnessed (locked) items: {w['locked_items']}; unwitnessed exploration items: {w['unwitnessed']['count']} "
             "(never cited by this deliverable)"]
    for smp in w["samples"]:
        rate = smp["state"] if smp["rate"] is None else f"{smp['rate']:.1%}"
        lines.append(f"- round {smp['round']} sample: {smp['size']} of {smp['of']} items, first-pass FAIL rate {rate}"
                     + (f", {smp['stale']} STALE (edited under the witness)" if smp["stale"] else "")
                     + (f" (above {fs.SAMPLE_HINT_RATE:.0%}: consider manifest build --round {smp['round']} --full)"
                        if smp["hint"] else ""))
    for n in w["unsampled_rounds"]:
        lines.append(f"- round {n}: no sample and no full build; nothing of it was witnessed")
    lines += _cost_lines(w)
    lines.append(f"- escalations: {_plain(w['escalations'])}; completeness certified {w['certified']}; terminated "
                 f"{w['terminated']}")
    # Plan 0004 R5: printed only when present, so a record computed before plan 0004 reads unchanged. Answers stay in
    # `escalation list --resolved` (verbatim text could carry a quote character into a block verify-doc scans).
    if w.get("steering"):
        lines.append("- steering and alarm decisions: " + _plain([f"{e['id']} {e['kind']} {e['decision']}"
                                                                 for e in w["steering"]]))
    if w.get("infra_stops"):
        lines.append(f"- infrastructure stops (no verdict, manifest kept for a retry): {len(w['infra_stops'])} "
                     + _plain([f"{d['manifest']} agent {d['agent']} ({d['by']})" for d in w["infra_stops"]]))
    if w.get("released"):
        lines.append(f"- witnesses released by decision (no verdict): {len(w['released'])} "
                     + _plain([f"{d['manifest']} agent {d['agent']} ({d['by']})" for d in w["released"]]))
    if w.get("contract_by_effect"):                  # plan 0005: absent from a record computed before it
        wm = w["witness_model"]
        lines.append(_unquoted(f"- witness model: {('pin ' + wm['pin']) if wm['pin'] else 'inherit'}; observed: "
                               f"{_plain(wm['observed'])}"))
        lines += [_exit_line(b) for b in w["exit_attempts"]]
        ro = w["reopens"]
        if ro["actor"] or ro["lock_release"]:
            lines.append(f"- phase reopens: by the actor {_plain(ro['actor'])}; by a lock release {_plain(ro['lock_release'])}")
    if w.get("orchestrator_never_judges"):           # plan 0006 C3: absent from a record computed before it
        lines += _worker_lines(w)
    return lines


def _worker_lines(w: dict) -> List[str]:
    """The plan 0006 record lines: worker runs and tokens by role with their results, who made every judgment (the G5
    deciding count beside the first-pass rate), and the remediation share of every phase's spend. Quote-free."""
    jobs, jg = w["jobs"], w["judgments"]
    roles = "; ".join(f"{role} {t['runs']} runs {_tokens(t)} ({t['applied']} applied, {t['partial']} partial, "
                      f"{t['refused']} refused, {t['rejected']} rejected rows)" for role, t in jobs["by_role"].items()) or "none"
    lines = [f"- worker jobs: {jobs['total']['runs']}, {_tokens(jobs['total'])}; by role: {roles}",
             f"- actor-typed judgments: {jg['actor_typed']} of {jg['events']} judgment events (worker {jg['worker']}, "
             f"decision {jg['decision']})" + (f"; foreign provenance on {len(jg['foreign_by'])} event(s)" if jg["foreign_by"] else "")]
    shares = []
    for key, row in w["remediation_share"].items():
        share = f"{row['share']:.1%}" if row["share"] is not None else "n/a"
        shares.append(f"{key} {share} ({row['remediation_tokens']} of {row['tokens']} tokens: REMEDIATION witnesses "
                      f"{row['remediation_witness_tokens']}, REMEDIATE jobs {row['remediate_job_tokens']})")
    lines.append("- remediation share: " + ("; ".join(shares) or "no run with usage"))
    return lines


def _tokens(t: dict) -> str:
    """`881657 tokens` or `tokens unknown (3 runs without usage)`; quote-free."""
    if t["tokens_unknown"] and not t["tokens"]:
        return f"tokens unknown ({t['tokens_unknown']} runs without usage)"
    return f"{t['tokens']} tokens" + (f" ({t['tokens_unknown']} runs without usage)" if t["tokens_unknown"] else "")


def _cost_lines(w: dict) -> List[str]:
    """The pilot metrics of plan 0003 C5 as record lines: runs and tokens by role, each round's runs, tokens and
    first-pass FAIL rate, locked-then-failed items, lineages. Every value is computed from the registry."""
    runs = w["runs"]
    lines = [f"- witness runs: {runs['total']['runs']}, {_tokens(runs['total'])}; by role: "
             + "; ".join(f"{role} {t['runs']} runs {_tokens(t)}" for role, t in runs["by_role"].items())]
    for r in w["first_pass"]:
        whole = runs["by_round"].get(str(r["round"])) or _run_tally([])
        rate = f"{r['against']}/{r['judged']} ({r['rate']:.1%})" if r["rate"] is not None else "none judged"
        lines.append(f"- round {r['round']} (phase {r['phase']}): {whole['runs']} runs, {_tokens(whole)}; first pass "
                     f"{r['runs']} runs {_tokens(r)} over {r['builds']} build(s), FAIL rate {rate}")
    ltf = w["locked_then_failed"]
    lines.append(f"- locked then failed: {ltf['count']} " + _plain([f"{h['id']} ({h['locked_by']} then {h['failed_by']}, "
                                                                        f"now {h['now']})" for h in ltf["items"]]))
    lg = w["lineages"]
    ratio = lg["remediation_runs_per_first_pass_fail"]
    lines.append(f"- lineages: longest {lg['longest']['generations']} generation(s) above {lg['longest']['id']}; most "
                 f"remediation FAILs {lg['most_remediation_fails']['fails']} on the {lg['most_remediation_fails']['root']} "
                 f"lineage; {lg['remediation_runs']} remediation runs for {lg['first_pass_fails']} first-pass FAILs"
                 + (f" ({ratio:.2f} per FAIL)" if ratio is not None else ""))
    return lines


def cmd_report(args: argparse.Namespace) -> int:
    """Print (or emit as JSON) the computed report; corpus drift is reported, not refused."""
    root = corpus_root(args)
    corpus = load_corpus(root)
    with st.open_registry(root, write=False) as reg:
        rep = compute_report(reg, args.round, args.phase, args.ask)
        rep["corpus_drift"] = reg.corpus_drift(corpus)
    if args.json:
        emit_json(rep)
    else:
        print_report(rep)
        if rep["corpus_drift"]:
            print(f"CORPUS DRIFT: {rep['corpus_drift']}")
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("report", help="every count and reconciliation line, computed from the registry")
    add_corpus_opts(p)
    p.add_argument("--round", type=int)
    p.add_argument("--phase")
    p.add_argument("--ask")
    p.set_defaults(func=cmd_report)
