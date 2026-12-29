#!/usr/bin/env python3
"""evidence_alarm.py -- BUDGET_ALARM: spend and yield thresholds that prompt, never ceilings (plan 0004 A6, R4; plan
0005 A4 adds refused runs).

user decision, 2026-11-02: "there is no ceiling. there is just reasonable and unreasonable ... turn it into an alarm to prompt
me to step in and approve. not fail closed." The plan 0003 pass bars become thresholds (evidence_flow_state
ALARM_RUNS_PER_PHASE, ALARM_TOKENS_PER_PHASE, ALARM_TOKENS_RUN, ALARM_REFUSED_PER_PHASE with ALARM_REFUSED_STEP). After
every ingest (a verdict or a witness death), `check` compares each phase's witness runs, subagent tokens and
procedurally refused runs (yield, not only spend), and the whole run's tokens, with its threshold; a value over a
threshold not yet alarmed raises ONE BUDGET_ALARM listing every threshold crossed. It pauses like any escalation
(a witness that already ran is still ingested: the recorder ignores BUDGET_ALARM), and once answered it refuses nothing:
`continue` moves each crossed threshold to max(threshold, value) + its step, `close-by-decision` closes the alarm's phase,
`terminate` ends the flow. No code path ends a run on spend.

Runs are ingested verdicts plus INFRA_STOP deaths after a witness's brief (it had begun judging); deaths and procedural
refusals are also counted apart on the card, the tokens a dead witness spent count toward the token thresholds (spend
is spend), and a witness released by a STEER counts nowhere. Plan 0006 C3 (R4): an ingested worker job is a run of
its phase like a verdict (its tokens and a procedural refusal count the same), shown by kind on the card.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from typing import Dict, Iterator, List, NamedTuple, Optional

import evidence_flow_state as fs
from evidence_flow_state import EscalationKind
from evidence_store import Registry

RUN_KEY = "tokens:run"


def _phase_key(phase: Optional[str]) -> str:
    return "none" if phase is None else str(phase)


def _tokens(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def tally(reg: Registry) -> Dict[str, dict]:
    """Per phase key ('none' for runs with no phase: FINDING and CRITIC): runs, their subagent tokens, procedural
    refusals among them, INFRA_STOP deaths and the tokens those deaths spent. Plan 0006 C3 (R4): a worker job is a run
    of its phase too, its tokens and a procedural refusal counted with the witnesses', and `workers` holds the per-kind
    rows (`ASK`, `DISPOSE`, `REMEDIATE`: runs, tokens, refused) the card prints under the phase."""
    rows: Dict[str, dict] = {}

    def row(phase: Optional[str]) -> dict:
        return rows.setdefault(_phase_key(phase), {"runs": 0, "tokens": 0, "refused": 0, "infra_stops": 0,
                                                   "infra_tokens": 0, "workers": {}})
    for _, v in fs.verdicts_in_order(reg.flow):
        r = row(v.get("phase"))
        r["runs"] += 1
        r["tokens"] += _tokens(v.get("subagent_tokens"))
        r["refused"] += 1 if v.get("refused") else 0
    for _, j in fs.jobs_in_order(reg.flow):
        r = row(j.get("phase"))
        w = r["workers"].setdefault(str(j.get("role")), {"runs": 0, "tokens": 0, "refused": 0})
        for part in (r, w):
            part["runs"] += 1
            part["tokens"] += _tokens(j.get("subagent_tokens"))
            part["refused"] += 1 if j.get("refused") else 0
    for rec in reg.flow["manifests"].values():
        for d in fs.died(rec):
            if fs.death_cause(d) != fs.DEATH_INFRA:
                continue                       # a witness released by a STEER is no infrastructure stop and no spend
            r = row(rec["manifest"].get("phase"))
            r["infra_stops"] += 1
            r["infra_tokens"] += _tokens(d.get("subagent_tokens"))
            # pyreview A Security-Ops: a witness that died after its brief had begun judging; it counts as a run, so a
            # death the actor caused is no uncounted retry.
            r["runs"] += 1 if d.get("briefed") else 0
    return rows


class Measure(NamedTuple):
    key: str
    value: int
    default: int                  # the threshold until a `continue` moves it
    step: int                     # what a `continue` adds
    phase: Optional[str]


def measures(reg: Registry) -> Iterator[Measure]:
    """(key, value, default threshold, step, phase) for every alarmed quantity. The step a `continue` adds is the
    default threshold, except for refused runs (plan 0005 A4), whose threshold is the most a phase takes without a
    card and whose step is its own."""
    rows = tally(reg)
    for key, r in sorted(rows.items()):
        phase = None if key == "none" else key
        yield Measure(f"runs:{key}", r["runs"], fs.ALARM_RUNS_PER_PHASE, fs.ALARM_RUNS_PER_PHASE, phase)
        yield Measure(f"tokens:{key}", r["tokens"] + r["infra_tokens"], fs.ALARM_TOKENS_PER_PHASE,
                      fs.ALARM_TOKENS_PER_PHASE, phase)
        yield Measure(f"refused:{key}", r["refused"], fs.ALARM_REFUSED_PER_PHASE, fs.ALARM_REFUSED_STEP, phase)
    total = sum(r["tokens"] + r["infra_tokens"] for r in rows.values())
    yield Measure(RUN_KEY, total, fs.ALARM_TOKENS_RUN, fs.ALARM_TOKENS_RUN, None)


def threshold(flow: dict, key: str, default: int) -> int:
    """The threshold in force for a key: a `continue` that moved it, else the seed `init --alarm-*` recorded for its kind
    (plan 0006 D6: `tokens` and `runs` seed every phase key, `tokens:run` the run total), else the module default."""
    alarms = flow.get("alarms") or {}
    moved = (alarms.get("thresholds") or {}).get(key)
    if moved is not None:
        return int(moved)
    seeds = alarms.get("defaults") or {}
    kind = key if key == RUN_KEY else key.split(":", 1)[0]
    return int(seeds.get(kind, default))


def check(reg: Registry) -> Optional[dict]:
    """The detail of one BUDGET_ALARM for every threshold crossed and not yet alarmed at its current value ({crossed,
    phase, table}), or None; none while a BUDGET_ALARM is already open (what crosses meanwhile alarms after it is
    answered). The crossings are marked alarmed here; the caller raises the escalation (`evidence_verdict._check_alarm`)
    and its flow event binds both. This module never imports the escalation stack (pyreview A Architecture)."""
    if any(e["kind"] == EscalationKind.BUDGET_ALARM for e in reg.open_escalations()):
        return None
    crossed = _crossed(reg, ((reg.flow.get("alarms") or {}).get("raised") or {}))
    if not crossed:
        return None
    state = reg.flow.setdefault("alarms", {})
    for c in crossed:
        state.setdefault("raised", {})[c["key"]] = c["threshold"]
    return {"crossed": crossed, "phase": _alarm_phase(reg, crossed), "table": tally(reg),
            "refusals": _refusals(reg, crossed)}


def _refusals(reg: Registry, crossed: List[dict]) -> List[dict]:
    """The refused runs of every phase whose `refused:` measure crossed, with what each refusal named (plan 0005 A4:
    the card shows the cause, so the answer is not a guess); a refused worker job (plan 0006 C3) is listed by its job
    id the same way."""
    keys = {c["key"].split(":", 1)[1] for c in crossed if c["key"].startswith("refused:")}
    out = [{"verdict": vid, "phase": v.get("phase"), "reason": str(v["refused"])[:400]}
           for vid, v in fs.verdicts_in_order(reg.flow) if v.get("refused") and _phase_key(v.get("phase")) in keys]
    out += [{"job": jid, "phase": j.get("phase"), "reason": str(j["refused"])[:400]}
            for jid, j in fs.jobs_in_order(reg.flow) if j.get("refused") and _phase_key(j.get("phase")) in keys]
    return out


def _crossed(reg: Registry, alarmed: Dict[str, int]) -> List[dict]:
    """Every measure over its threshold in force and not yet alarmed at that threshold."""
    out = []
    for key, value, default, step, phase in measures(reg):
        thr = threshold(reg.flow, key, default)
        if value > thr and alarmed.get(key) != thr:
            out.append({"key": key, "value": value, "threshold": thr, "step": step, "phase": phase})
    return out


def _alarm_phase(reg: Registry, crossed: List[dict]) -> Optional[str]:
    """The one phase every crossing names, when it is open and holds a round (`close-by-decision` closes it); else
    None."""
    phases = {c["phase"] for c in crossed}
    phase = next(iter(phases)) if len(phases) == 1 else None
    if phase is not None and (fs.phase_closed(reg.flow, phase) or
                              not any(r["phase"] == phase for r in reg.flow["rounds"].values())):
        return None
    return phase


def raise_thresholds(reg: Registry, esc: dict) -> List[dict]:
    """Every threshold a BUDGET_ALARM lists moves to max(threshold, value now) + its step (on `continue`, and on every
    other answer too, so an unspent close-by-decision cannot leave a key that never alarms again). The value
    is read at resolve time: witnesses already running are ingested while the card is open (the recorder ignores
    BUDGET_ALARM), and stepping from the value at raise time would alarm again on the next one."""
    now_values = {key: value for key, value, _, _, _ in measures(reg)}
    state = reg.flow.setdefault("alarms", {})
    moved = []
    for c in esc.get("crossed") or []:
        new = max(int(c["threshold"]), int(c["value"]), now_values.get(c["key"], 0)) + int(c["step"])
        state.setdefault("thresholds", {})[c["key"]] = new
        moved.append({"key": c["key"], "from": c["threshold"], "to": new})
    return moved


def card_lines(esc: dict, table: Optional[Dict[str, dict]] = None) -> List[str]:
    """The BUDGET_ALARM card body: what crossed (at raise), the per-phase table (`table`: as it stands now when the
    caller passes the live tally, else as recorded at raise), and that nothing was refused."""
    lines = [f"  {c['key']}: {c['value']} over the threshold {c['threshold']} (step {c['step']})"
             for c in esc.get("crossed") or []]
    lines.append("  per phase now (runs, subagent tokens, procedural refusals, infrastructure stops and their tokens; "
                 "worker jobs are runs of their phase, listed by kind under it):")
    for key, r in sorted((table if table is not None else esc.get("table") or {}).items()):
        lines.append(f"    {key}: {r['runs']} runs, {r['tokens']} tokens, {r['refused']} refused, {r['infra_stops']} "
                     f"INFRA_STOP ({r['infra_tokens']} tokens)")
        lines += [f"      workers {role} {w['runs']} runs {w['tokens']} tokens, {w['refused']} refused"
                  for role, w in sorted((r.get("workers") or {}).items())]
    if esc.get("refusals"):
        lines.append("  the refused runs, as the recorder named them (read the witness's own commands before steering):")
        lines += [f"    {r.get('verdict') or r.get('job')} ({r['phase']}): {r['reason']}" for r in esc["refusals"]]
    lines.append("  nothing was refused on spend; this is a prompt to approve the spend or steer, never a ceiling")
    return lines
