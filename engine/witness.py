#!/usr/bin/env python3
"""witness.py -- state hub for the research-agent2 in-session accountability layer.

Manages per-notebook witness state and a ranked gotchas ledger. The witness-gate
PreToolUse hook reads this state to decide whether a notebook may run Q&A; the
live research session (the actor) and the witness subagent write to it.

State model (observability/witness-state/<notebook_id>.json):
  observer_mode        -- is this notebook running under the observer protocol
  methodology_loaded   -- did the session actually read the full methodology
  asks_since_witness   -- Q&A questions issued since the last witness verdict
  last_verdict         -- {phase, result PASS|FAIL, severity, at, deviations}
  checkpoints[]        -- actor-emitted phase-boundary snapshots
  verdicts[]           -- witness verdicts, append-only
  schema               -- 2 once the evidence flow (plan 0002) projects a `gate` block here
  gate                 -- schema 2: derived from the evidence registry (evidence_flow.gate_block); never
                          the source of truth, rewritten after every round/manifest/verdict transition

Gotchas ledger (observability/gotchas.json): deviations discovered and corrected,
ranked by recurrence, surfaced at the top of every new observer session so the
methodology self-improves.

Commands:
  init      --notebook ID [--question Q] [--mode M]   create/refresh state, print top gotchas
  loaded    --notebook ID                             mark full methodology as read
  status    --notebook ID [--json]                    show current state
  checkpoint --notebook ID --phase P [--data JSON]    append a phase checkpoint
  verdict   --notebook ID --phase P --result PASS|FAIL [--severity S] [--deviations TXT] [--from-agent ID]
            schema 2: --from-agent is required and the result is the one the registry ingested for
            that agent's transcript (a typed --result that differs is refused; no self-PASS)
  completeness --notebook ID --result CLEAN|OPEN ... [--from-agent ID]
            schema 2: --from-agent must name an ingested CRITIC-role verdict (Phase D/E build them)
  gotcha-add --text TXT [--rule ID]                   add/increment a gotcha
  gotcha-list [--top N] [--json]                      list ranked gotchas

Exit 0 on success, 1 on usage/state error.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evidence_io import Refused, atomic_write_json, evidence_dir, now, project_root  # noqa: E402
# The state-file helpers live in witness_state (T-0002-d-R6: the hook-side library must not import this CLI);
# re-exported so `witness.load_state`, `witness.state_path`, ... keep working for callers and tests.
from witness_state import (NOTEBOOK_RE, load_state, save_state, schema2, state_dir, state_lock,  # noqa: E402,F401
                           state_path, update_gate, valid_notebook)


def gotchas_path() -> Path:
    return Path(os.environ.get("WITNESS_GOTCHAS", str(project_root() / "observability" / "gotchas.json")))


def registry_verdict(notebook_id: str, agent_id: str) -> "tuple[dict, dict, bool]":
    """(the verdict the registry ingested from this agent's transcript, the newest verdict, whether the
    registry is paused by an open remediation or escalation). The registry is loaded with full integrity
    verification; a missing verdict is a refusal."""
    import evidence_flow_state as fs  # noqa: PLC0415 -- only schema-2 commands need the registry stack
    import evidence_store  # noqa: PLC0415
    reg = evidence_store.Registry.load(evidence_dir() / notebook_id)
    v = fs.verdict_by_agent(reg.flow, agent_id)
    if v is None:
        raise Refused(f"the registry holds no ingested verdict from agent {agent_id}; run `evidence.py verdict "
                      f"ingest --agent {agent_id}` first")
    paused = bool(reg.flow.get("remediation")) or bool(reg.open_escalations())
    return v, fs.latest_verdict(reg.flow), paused


def load_gotchas() -> list[dict]:
    if not gotchas_path().is_file():
        return []
    try:
        data = json.loads(gotchas_path().read_text())
        return data.get("gotchas", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    except (json.JSONDecodeError, OSError):
        return []


def save_gotchas(gotchas: list[dict]) -> None:
    atomic_write_json(gotchas_path(), {"gotchas": gotchas})


def ranked_gotchas(top: int | None = None) -> list[dict]:
    g = sorted(load_gotchas(), key=lambda x: (x.get("count", 1), x.get("last_seen", "")), reverse=True)
    return g[:top] if top else g


# --- commands ---------------------------------------------------------------

def cmd_init(a: argparse.Namespace) -> int:
    state = load_state(a.notebook, strict=True) or {}
    state.update({
        "notebook_id": a.notebook,
        "observer_mode": True,
        "created_at": state.get("created_at", now()),
        "updated_at": now(),
        "methodology_loaded": state.get("methodology_loaded", False),
        "asks_since_witness": state.get("asks_since_witness", 0),
        "last_verdict": state.get("last_verdict"),
        "checkpoints": state.get("checkpoints", []),
        "verdicts": state.get("verdicts", []),
    })
    if a.question:
        state["central_question"] = a.question
    if a.mode:
        state["output_mode"] = a.mode
    save_state(state)
    print(f"Observer mode ENABLED for notebook {a.notebook}")
    print(f"  state: {state_path(a.notebook)}")
    print(f"  methodology_loaded: {state['methodology_loaded']} (run `witness.py loaded` after reading the full SKILL)")
    top = ranked_gotchas(top=a.top or 7)
    if top:
        print("\n  Top recurring gotchas (seed for this session -- avoid repeating):")
        for i, g in enumerate(top, 1):
            rule = f" [{g['rule']}]" if g.get("rule") else ""
            print(f"    {i}. (x{g.get('count',1)}){rule} {g.get('text','')}")
    else:
        print("\n  No gotchas recorded yet.")
    return 0


def cmd_loaded(a: argparse.Namespace) -> int:
    state = load_state(a.notebook, strict=True)
    if not state:
        print(f"ERROR: no observer state for {a.notebook}. Run `witness.py init` first.", file=sys.stderr)
        return 1
    state["methodology_loaded"] = True
    state["updated_at"] = now()
    save_state(state)
    print(f"methodology_loaded = True for {a.notebook}. Q&A gate unlocked (pending witness cadence).")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    state = load_state(a.notebook)
    if not state:
        print(f"No observer state for {a.notebook}.", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(state, indent=2))
        return 0
    lv = state.get("last_verdict")
    print(f"Notebook {a.notebook}")
    print(f"  observer_mode:       {state.get('observer_mode')}")
    print(f"  methodology_loaded:  {state.get('methodology_loaded')}")
    print(f"  asks_since_witness:  {state.get('asks_since_witness')}")
    print(f"  checkpoints:         {len(state.get('checkpoints', []))}")
    print(f"  verdicts:            {len(state.get('verdicts', []))}")
    print(f"  last_verdict:        {lv['result'] + ' @ phase ' + lv.get('phase','?') if lv else 'none'}")
    print(f"  completeness_certified: {state.get('completeness_certified', False)}")
    print(f"  completeness_passes: {len(state.get('completeness_passes', []))}")
    gate = state.get("gate")
    if gate:
        print(f"  schema:              {state.get('schema')}")
        print(f"  gate:                {json.dumps(gate, sort_keys=True)}")
    return 0


def cmd_checkpoint(a: argparse.Namespace) -> int:
    state = load_state(a.notebook, strict=True)
    if not state:
        print(f"ERROR: no observer state for {a.notebook}. Run `witness.py init` first.", file=sys.stderr)
        return 1
    data = {}
    if a.data:
        try:
            data = json.loads(a.data)
        except json.JSONDecodeError:
            print("ERROR: --data must be valid JSON.", file=sys.stderr)
            return 1
    state.setdefault("checkpoints", []).append({"phase": a.phase, "at": now(), "data": data})
    state["updated_at"] = now()
    save_state(state)
    print(f"Checkpoint recorded for phase {a.phase} ({len(state['checkpoints'])} total).")
    return 0


def _schema2_source(state: dict, args: argparse.Namespace, result: str, roles: tuple) -> dict:
    """Schema 1 (no evidence registry for the notebook): an optional --from-agent is recorded as given.
    Schema 2 (plan 0002 C4): --from-agent is required and must name the NEWEST verdict the registry
    ingested, from that agent's own transcript, in one of `roles`, for this --phase, with the result ingest
    computed; it is recorded once; a PASS is refused while a remediation or escalation is open. Nothing
    the actor types can therefore produce or revive a PASS (no self-PASS, no replay)."""
    agent = getattr(args, "from_agent", None)
    if state.get("notebook_id") != args.notebook:
        raise Refused(f"state file names notebook {state.get('notebook_id')!r}, not {args.notebook}")
    if not schema2(args.notebook):
        return {"from_agent": agent} if agent else {}
    if not agent:
        raise Refused("this notebook has an evidence registry (schema-2 flow): verdicts come only from an "
                      "ingested witness transcript; pass --from-agent ID")
    v, newest, paused = registry_verdict(args.notebook, agent)
    if v.get("role") not in roles:
        raise Refused(f"agent {agent}'s verdict {v['id']} is a {v.get('role')} verdict; this command records "
                      f"{'/'.join(roles)} verdicts only")
    if v.get("result") != result:
        raise Refused(f"the registry ingested {v['result']} for agent {agent} ({v['id']}); a typed result that "
                      "differs is refused")
    if newest is not None and newest["id"] != v["id"]:
        raise Refused(f"{v['id']} is not the newest verdict ({newest['id']} is); an older verdict is not re-recorded")
    if v.get("phase") != getattr(args, "phase", v.get("phase")):
        raise Refused(f"{v['id']} belongs to phase {v.get('phase')}, not {args.phase}")
    if any(x.get("registry_verdict") == v["id"] for x in state.get("verdicts", []) + state.get("completeness_passes", [])):
        raise Refused(f"{v['id']} is already recorded; a verdict is recorded once")
    if result == "PASS" and paused:
        raise Refused(f"{v['id']} is a PASS but the registry is paused (remediation or escalation open); a PASS "
                      "stands only when the phase is clear")
    return {"from_agent": agent, "registry_verdict": v["id"], "manifest": v.get("manifest"),
            "certified": v.get("result") == "PASS"}


def cmd_verdict(a: argparse.Namespace) -> int:
    state = load_state(a.notebook, strict=True)
    if not state:
        print(f"ERROR: no observer state for {a.notebook}. Run `witness.py init` first.", file=sys.stderr)
        return 1
    result = a.result.upper()
    if result not in ("PASS", "FAIL"):
        print("ERROR: --result must be PASS or FAIL.", file=sys.stderr)
        return 1
    source = _schema2_source(state, a, result, roles=("ROUND", "REMEDIATION", "EXIT"))
    verdict = {
        "phase": a.phase,
        "result": result,
        "severity": a.severity or ("none" if result == "PASS" else "major"),
        "at": now(),
        "deviations": a.deviations or "",
        **source,
    }
    state.setdefault("verdicts", []).append(verdict)
    state["last_verdict"] = verdict
    state["asks_since_witness"] = 0  # witness ran -> reset the cadence counter
    state["updated_at"] = now()
    save_state(state)
    print(f"Witness verdict {result} recorded for phase {a.phase}. Ask counter reset.")
    if result == "FAIL":
        print("  Q&A remains BLOCKED until a corrected PASS verdict is recorded.")
        print("  After remediating, record the fix as a gotcha: witness.py gotcha-add --text '...' --rule <id>")
    return 0


def cmd_completeness(a: argparse.Namespace) -> int:
    """Record an adversarial completeness-critic pass. CLEAN sets
    completeness_certified=true, which the completeness-gate requires before the
    findings deliverable may be written. OPEN records remaining veins and keeps
    termination blocked."""
    state = load_state(a.notebook, strict=True)
    if not state:
        print(f"ERROR: no observer state for {a.notebook}. Run `witness.py init` first.", file=sys.stderr)
        return 1
    result = a.result.upper()
    if result not in ("CLEAN", "OPEN"):
        print("ERROR: --result must be CLEAN or OPEN.", file=sys.stderr)
        return 1
    source = _schema2_source(state, a, "PASS" if result == "CLEAN" else "FAIL", roles=("CRITIC",))
    entry = {
        "result": result,
        "at": now(),
        "critic": a.critic or "cold-subagent+actor",
        "veins": a.veins or "",
        "parts": a.parts or "",
        **source,
    }
    state.setdefault("completeness_passes", []).append(entry)
    state["last_completeness"] = entry
    state["completeness_certified"] = (result == "CLEAN")
    state["updated_at"] = now()
    save_state(state)
    if result == "CLEAN":
        print(f"Completeness CERTIFIED for {a.notebook}. Deliverable write unlocked.")
        print("  (spec-coverage + zero bar-clearing veins, per the saturation_bar).")
    else:
        print(f"Completeness OPEN for {a.notebook}: remaining veins recorded. Termination BLOCKED.")
        if a.veins:
            print(f"  Open veins: {a.veins}")
        print("  Chase the veins, then re-run the completeness critic. Do NOT write the deliverable yet.")
    return 0


def cmd_gotcha_add(a: argparse.Namespace) -> int:
    gotchas = load_gotchas()
    text = a.text.strip()
    for g in gotchas:
        if g.get("text", "").strip().lower() == text.lower():
            g["count"] = g.get("count", 1) + 1
            g["last_seen"] = now()
            if a.rule:
                g["rule"] = a.rule
            save_gotchas(gotchas)
            print(f"Gotcha incremented (count={g['count']}): {text}")
            return 0
    gotchas.append({
        "text": text,
        "rule": a.rule or "",
        "count": 1,
        "first_seen": now(),
        "last_seen": now(),
    })
    save_gotchas(gotchas)
    print(f"Gotcha added: {text}")
    return 0


def cmd_gotcha_list(a: argparse.Namespace) -> int:
    g = ranked_gotchas(top=a.top)
    if a.json:
        print(json.dumps(g, indent=2))
        return 0
    if not g:
        print("No gotchas recorded.")
        return 0
    for i, x in enumerate(g, 1):
        rule = f" [{x['rule']}]" if x.get("rule") else ""
        print(f"{i}. (x{x.get('count',1)}){rule} {x.get('text','')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="research-agent2 witness state hub", allow_abbrev=False)
    sub = p.add_subparsers(dest="cmd", required=True,                       # no `--from-ag` style abbreviations
                           parser_class=functools.partial(argparse.ArgumentParser, allow_abbrev=False))

    pi = sub.add_parser("init"); pi.add_argument("--notebook", required=True)
    pi.add_argument("--question"); pi.add_argument("--mode"); pi.add_argument("--top", type=int)
    pi.set_defaults(fn=cmd_init)

    pl = sub.add_parser("loaded"); pl.add_argument("--notebook", required=True); pl.set_defaults(fn=cmd_loaded)

    ps = sub.add_parser("status"); ps.add_argument("--notebook", required=True)
    ps.add_argument("--json", action="store_true"); ps.set_defaults(fn=cmd_status)

    pc = sub.add_parser("checkpoint"); pc.add_argument("--notebook", required=True)
    pc.add_argument("--phase", required=True); pc.add_argument("--data"); pc.set_defaults(fn=cmd_checkpoint)

    pv = sub.add_parser("verdict"); pv.add_argument("--notebook", required=True)
    pv.add_argument("--phase", required=True); pv.add_argument("--result", required=True)
    pv.add_argument("--severity"); pv.add_argument("--deviations")
    pv.add_argument("--from-agent", help="the witness agent id (required for schema-2 notebooks)")
    pv.set_defaults(fn=cmd_verdict)

    pcomp = sub.add_parser("completeness"); pcomp.add_argument("--notebook", required=True)
    pcomp.add_argument("--result", required=True, help="CLEAN | OPEN")
    pcomp.add_argument("--veins", help="remaining high-value veins if OPEN")
    pcomp.add_argument("--parts", help="deliverable parts confirmed saturated")
    pcomp.add_argument("--critic", help="critic composition label")
    pcomp.add_argument("--from-agent", help="the CRITIC agent id (required for schema-2 notebooks)")
    pcomp.set_defaults(fn=cmd_completeness)

    pga = sub.add_parser("gotcha-add"); pga.add_argument("--text", required=True)
    pga.add_argument("--rule"); pga.set_defaults(fn=cmd_gotcha_add)

    pgl = sub.add_parser("gotcha-list"); pgl.add_argument("--top", type=int)
    pgl.add_argument("--json", action="store_true"); pgl.set_defaults(fn=cmd_gotcha_list)

    a = p.parse_args(argv)
    try:
        if getattr(a, "notebook", None):
            with state_lock(a.notebook):          # one writer per notebook state file at a time
                return a.fn(a)
        return a.fn(a)
    except Refused as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
