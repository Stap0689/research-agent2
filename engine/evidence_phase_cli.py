#!/usr/bin/env python3
"""evidence_phase_cli.py -- Phase D verbs of evidence.py: the brief, the manifest recheck, territory, phases,
the cycle record and escalations (plan 0002 Phase D2-D5).

  brief      --manifest SHA12 [--notebook NB]           the witness brief, rendered on the fly (read-only)
  recheck    --manifest SHA12 [--notebook NB]           the witness's Step 0: replay + hash recompute; first
                                                        line `RA2-RECHECK manifest=... result=CLEAN|CHANGED|DRIFT`
  recheck    corpus                                     after `dump --refresh` (evidence_flow_cli.cmd_recheck_corpus)
  territory  show --phase P | propose --phase P (--from-verdict V | --label L [--sid S --find F] [--status S]
                                                        [--claims C1,C2 | --lead L])   COVERED / BOUNDARY need backing
  phase      exit-request --phase P                     reconcile, then build the EXIT manifest(s) and count the
                                                        request (refused while a frozen thread is still to chase)
  phase      status [--phase P]                         phases, exit-fail streaks, territory versions, closures
  phase      close --by-decision E                      user-only: closes on a recorded closing decision
                                                        (close-terminal also terminates the research)
  phase      reopen --phase P --reason R                a CLOSED phase back to OPEN (plan 0005 A7); nothing deleted
  cycle-record --phase P | --round N                    what the user sees on EXIT_STALL | on ROUND_STALL (plan 0003 A9)
  escalation show E | list [--resolved] | raise --kind CLOSE_BY_DECISION --phase P --note TXT
             | raise --kind TERMINATE --note TXT          the actor asks to end the whole flow (T-0002-f-15)
             | raise --kind STEER --note TXT [--phase P] [--blocked TXT] [--correction VERB --item ID ... | --successor F
               | --manifest SHA --agent ID]               a dead end shown to the user with its fix (plan 0004 R2)
  escalation resolve E --decision OPT --answer "verbatim"   user-only: records the user's prompted decision

`brief` and `recheck --manifest` name no notebook by default: the registry is found by the manifest sha.
Exit codes: 0 ok; 1 usage; 3 refused; 4 a recheck that is not CLEAN.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

import evidence_brief as br
import evidence_escalation as es
import evidence_flow as fl
import evidence_flow_state as fs
import evidence_gate as gate
import evidence_recheck as rc
import evidence_stall as stall
import evidence_store as st
import evidence_territory as tt
from evidence_claims import add_group
from evidence_corpus import Corpus, add_corpus_opts, corpus_root, load_corpus
from evidence_flow_cli import guarded, cmd_recheck_corpus, witness_pin
from evidence_io import EXIT_HITS, EXIT_OK, EXIT_REFUSED, Refused, Usage, emit_json, printable


def _root_for_manifest(args: argparse.Namespace) -> Path:
    if getattr(args, "corpus", None) or getattr(args, "notebook", None):
        return corpus_root(args)
    return gate.registry_root_for_manifest(args.manifest)


def cmd_brief(args: argparse.Namespace) -> int:
    """Print the brief for an OUTSTANDING manifest (read-only; the witness runs this first)."""
    root = _root_for_manifest(args)
    with st.open_registry(root, write=False) as reg:
        rec = fl.find_manifest(reg, args.manifest)
        if rec["status"] != fs.OUTSTANDING:
            raise Refused(f"manifest {rec['manifest']['sha'][:12]} is {rec['status']}; only an OUTSTANDING manifest is "
                          "briefed")
    # The pages frozen at build (plan 0005, `br.freeze`), one page per call, each sized to land whole in the witness's
    # transcript (plan 0004 Phase C): every page comes from the one render its footer hashes were recorded from.
    sys.stdout.write(br.frozen_page(root, rec, getattr(args, "page", None)))
    return EXIT_OK


def cmd_recheck(args: argparse.Namespace) -> int:
    """`recheck --manifest SHA12`: the witness's Step 0. Prints the RA2-RECHECK line first, then every change.
    Exit 4 unless CLEAN, 3 on corpus drift. Without --manifest the group prints its usage (exit 1)."""
    if not args.manifest:
        raise Usage("recheck needs --manifest SHA12 (the witness's Step 0) or the verb `corpus` (after a refresh)")
    root = _root_for_manifest(args)
    corpus = load_corpus(root)
    with st.open_registry(root, write=False) as reg:
        rec = fl.find_manifest(reg, args.manifest)
        out = rc.recheck_manifest(reg, corpus, rec)
    print(fs.recheck_line(out["manifest"], out["result"], out["items"], out["registry"]))
    if args.json:
        emit_json(out)
    else:
        for k, v in out["changed"].items():
            print(printable(f"  {k}: {v}"))
        for k, v in (out.get("exempt") or {}).items():          # plan 0006 B1: a sibling job's move, said, not counted
            print(printable(f"  {k}: {v}"))
    if out["result"] == "DRIFT":
        return EXIT_REFUSED
    return EXIT_OK if out["result"] == "CLEAN" else EXIT_HITS


# --------------------------------------------------------------------------- territory


def cmd_territory_show(args: argparse.Namespace) -> int:
    """The frozen territory of a phase: threads with status and pins, pending proposals, the exit-FAIL streak."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        out = tt.show(reg, args.phase)
    if args.json:
        emit_json(out)
        return EXIT_OK
    t = out["territory"]
    if t is None:
        print(f"phase {args.phase}: no frozen territory yet (exit verdict #1 freezes version 1)")
        return EXIT_OK
    print(f"phase {args.phase} territory v{t['version']} sha {t['sha'][:12]} ({len(t['threads'])} threads, "
          f"{len(fs.proposals(t))} proposals); exit fails {out['exit_fails']}; phase {out['phase_record']['status']}")
    for label, th in sorted(t["threads"].items()):
        print(printable(f"  {th['status']:<9}{' PINNED ' + th['pinned_by'] if th.get('pinned_by') else ''} {label}"
                        f"{_backing_text(th)}"))
    for label, p in sorted(fs.proposals(t).items()):
        print(printable(f"  PROPOSED by {p.get('by')}: {label}"))
    return EXIT_OK


def _backing_text(th: dict) -> str:
    b = th.get("backing") or {}
    if b.get("claims"):
        return f"  [backed by claims {b['claims']}]"
    if b.get("lead"):
        return f"  [backed by lead {b['lead']}, absence claim {b.get('claim')}]"
    if th["status"] == fs.ThreadStatus.OPEN:
        return f"  [to chase; witness suggested {th['suggested']}]" if th.get("suggested") else "  [to chase]"
    return "" if th.get("pinned_by") else "  [UNBACKED: re-mark it with --claims or --lead]"


def cmd_territory_propose(args: argparse.Namespace) -> int:
    """The next territory version: accept a verdict's locating proposals, or add one actor thread / status change."""
    substance = [{"sid": args.sid, "find": args.find}] if args.sid or args.find else None
    if substance and not (args.sid and args.find):
        raise Usage("--sid and --find go together")
    claims = [c.strip() for c in (args.claims or "").split(",") if c.strip()] or None

    def step(reg: st.Registry, corpus: Optional[Corpus]) -> dict:
        return tt.propose(reg, corpus, args.phase, from_verdict=args.from_verdict, label=args.label,
                          substance=substance, status=args.status, claims=claims, lead=args.lead,
                          note=args.note or "")
    _, version = gate.transition(corpus_root(args), step, corpus=True)
    print(f"phase {args.phase} territory v{version['version']} sha {version['sha'][:12]}: {len(version['threads'])} threads")
    return EXIT_OK


# --------------------------------------------------------------------------- phases and the cycle record


def cmd_phase_exit_request(args: argparse.Namespace) -> int:
    """Reconcile the server history (T-0002-f-17), then build the EXIT manifest(s) for a phase and count the
    request on its record."""
    def build(reg: st.Registry, corpus: Optional[Corpus]) -> List[dict]:
        built = fl.exit_request(reg, args.phase)
        br.freeze(reg, corpus, built)
        return built
    built = guarded(args, "phase exit-request", build, corpus=True)
    pin = witness_pin(args)
    for m in built:
        print(f"exit manifest {m['sha'][:12]} shard {m['shard'][0]}/{m['shard'][1]}")
        print("  " + fs.render_prompt(m).replace("\n", "\n  "))
        print("  " + fs.spawn_line(pin))
    return EXIT_OK


def _phase_rows(reg: st.Registry, only: Optional[str]) -> dict:
    phases = sorted({r["phase"] for r in reg.flow["rounds"].values()} | set(reg.flow.get("phases") or {}))
    if only:
        phases = [p for p in phases if p == only]
    out = {p: {"record": fs.phase_record(reg.flow, p), "exit_fails": fs.exit_fails(reg.flow, p),
               "territory_version": (fs.territory(reg.flow, p) or {}).get("version"),
               "rounds": sorted(fl.phase_rounds(reg, p))} for p in phases}
    out["_gate"] = {"completeness_certified": fs.certificate_stands(reg.data, reg.items_sha()),
                    "terminated": bool(reg.flow.get("terminated")),
                    "open_escalations": [e["id"] for e in reg.open_escalations()]}
    return out


def cmd_phase_status(args: argparse.Namespace) -> int:
    """Every phase's record, exit-FAIL streak, territory version and rounds, plus the two gate fields."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        out = _phase_rows(reg, args.phase)
    if args.json:
        emit_json(out)
        return EXIT_OK
    for p, row in out.items():
        if p == "_gate":
            continue
        closed = row["record"].get("closed") or {}
        where = f" by {closed.get('by')} at {closed.get('at')}" if closed else ""
        print(f"phase {p}: {row['record']['status']}{where}; rounds {row['rounds']}; exit fails {row['exit_fails']}; "
              f"territory v{row['territory_version']}")
        if closed.get("gaps"):
            print(printable(f"  named gaps: {closed['gaps']}"))
        for r in fs.phase_reopens(row["record"]):
            was = r.get("was") or {}
            kind = "" if r["kind"] == fs.REOPEN_ACTOR else " [lock release]"
            print(printable(f"  reopened {r.get('at')} by {r.get('by')}{kind} (was closed by {was.get('by')}): "
                            f"{r.get('reason') or r.get('items')}"))
    g = out["_gate"]
    print(f"completeness_certified {g['completeness_certified']}; terminated {g['terminated']}; open escalations "
          f"{g['open_escalations'] or 'none'}")
    return EXIT_OK


def cmd_phase_close(args: argparse.Namespace) -> int:
    """User-only: close a phase on a recorded closing decision (`escalation resolve ... close-by-decision | close |
    close-terminal`)."""
    _, record = gate.transition(corpus_root(args), lambda reg, _c: es.close_by_decision(reg, args.by_decision),
                                paused_ok=True)
    c = record["closed"]
    print(printable(f"phase closed by decision {c['escalation']} ({c['decision']}); gaps {c['gaps']}; voided "
                    f"{c['voided'] or 'none'}" + ("; research TERMINATED" if c["decision"] in fs.TERMINAL_DECISIONS else "")))
    return EXIT_OK


def cmd_phase_reopen(args: argparse.Namespace) -> int:
    """`phase reopen --phase P --reason ...` (plan 0005 A7): a CLOSED phase back to OPEN; nothing is deleted."""
    _, rec = gate.transition(corpus_root(args), lambda reg, _c: fl.reopen_phase(reg, args.phase, args.reason))
    latest = fs.latest_reopen(rec) or {}
    was = latest.get("was") or {}
    print(printable(f"phase {args.phase} REOPENED (was closed by {was.get('by')} at {was.get('at')}): {latest.get('reason')}. "
                    "Its exit verdicts and exit-FAIL streak stand; the territory keeps its version and the next judging "
                    "exit re-judges it; any CRITIC certificate is void"))
    return EXIT_OK


def cmd_cycle_record(args: argparse.Namespace) -> int:
    """The exit-cycle record the user decides on at EXIT_STALL (--phase), or the round cycle record they decide on at
    ROUND_STALL (--round, plan 0003 A9)."""
    if (args.phase is None) == (args.round is None):
        raise Usage("pass exactly one of --phase P (EXIT_STALL) or --round N (ROUND_STALL)")
    with st.open_registry(corpus_root(args), write=False) as reg:
        rec = tt.cycle_record(reg, args.phase) if args.phase is not None else stall.round_cycle_record(reg, args.round)
    if args.json:
        emit_json(rec)
    else:
        print(tt.render_cycle_record(rec) if args.phase is not None else stall.render_round_cycle_record(rec))
    return EXIT_OK


# --------------------------------------------------------------------------- escalations


def cmd_escalation_show(args: argparse.Namespace) -> int:
    """The evidence card and options of one escalation (paste it before asking the user)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        esc = es.find(reg, args.id)
        text = es.card(reg, esc)
    if args.json:
        emit_json(esc)
    else:
        print(text)
    return EXIT_OK


def cmd_escalation_list(args: argparse.Namespace) -> int:
    """The OPEN escalations, or with --resolved the recorded decisions."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        items = es.listing(reg, args.resolved)
    if args.json:
        emit_json(items)
    else:
        print(es.render_list(items))
    return EXIT_OK


ACTOR_KINDS = (fs.EscalationKind.CLOSE_BY_DECISION, fs.EscalationKind.TERMINATE, fs.EscalationKind.STEER)


def _correction(args: argparse.Namespace) -> Optional[dict]:
    """The correction an actor-raised STEER carries (plan 0004 A1): `--correction VERB` with its arguments; validated
    against the tool's dead-end predicate when the STEER is raised (evidence_escalation.validate_correction)."""
    if not args.correction:
        if args.item or args.successor or args.manifest or args.agent:
            raise Usage("--item, --successor, --manifest and --agent go with --correction")
        return None
    if args.correction == "drop-remediation":
        return {"verb": args.correction, "items": list(dict.fromkeys(args.item or []))}
    if args.correction == "release-witness":
        if not (args.manifest and args.agent):
            raise Usage("release-witness needs --manifest SHA12 and --agent ID")
        return {"verb": args.correction, "manifest": args.manifest, "agent": args.agent}
    if args.correction == "finding-retire":
        if len(args.item or []) != 1:
            raise Usage("finding-retire needs exactly one --item F<n> (and optionally --successor F<m>)")
        return {"verb": args.correction, "item": args.item[0], "successor": args.successor}
    raise Usage(f"--correction must be one of {list(fs.CORRECTION_VERBS)}")


def cmd_escalation_raise(args: argparse.Namespace) -> int:
    """The actor raises CLOSE_BY_DECISION (a phase), TERMINATE (the flow) or STEER (a dead end, plan 0004 R2: what is
    blocked, why, and optionally the correction to apply); every other kind is raised by the tool. The registry pauses."""
    kind = args.kind
    if kind not in ACTOR_KINDS:
        raise Usage("the actor raises CLOSE_BY_DECISION, TERMINATE or STEER only; every other kind is raised by the tool")
    if kind == fs.EscalationKind.TERMINATE and args.phase:
        raise Usage("TERMINATE ends the whole flow; it takes no --phase")
    if kind == fs.EscalationKind.CLOSE_BY_DECISION and not args.phase:
        raise Usage("CLOSE_BY_DECISION needs --phase P")
    if kind != fs.EscalationKind.STEER and (args.correction or args.blocked):
        raise Usage("--correction and --blocked go with --kind STEER")
    correction = _correction(args) if kind == fs.EscalationKind.STEER else None

    def step(reg: st.Registry, _c: Optional[Corpus]) -> dict:
        if kind == fs.EscalationKind.TERMINATE:
            return es.raise_terminate(reg, args.note or "")
        if kind == fs.EscalationKind.STEER:
            return es.raise_steer(reg, args.blocked or "raised by the actor", args.note or "", correction, args.phase)
        return es.raise_close_by_decision(reg, args.phase, args.note or "")
    _, esc = gate.transition(corpus_root(args), step, paused_ok=kind == fs.EscalationKind.STEER)
    what = "flow" if kind == fs.EscalationKind.TERMINATE or not args.phase else "phase"
    print(f"{esc['id']} {esc['kind']} OPEN: the {what} is paused. Run `escalation show {esc['id']}`, paste the card, ask "
          "the user, then `escalation resolve`.")
    return EXIT_OK


def cmd_escalation_resolve(args: argparse.Namespace) -> int:
    """User-only: record the user's decision and verbatim answer; the decision carries."""
    _, esc = gate.transition(corpus_root(args), lambda reg, _c: es.resolve(reg, args.id, args.decision, args.answer),
                             paused_ok=True)
    print(printable(f"{esc['id']} {esc['kind']} RESOLVED: {esc['decision']} (answer recorded verbatim)"))
    applied = esc.get("applied") or {}
    if esc["decision"] == "terminate" and applied:                     # written by es.terminate
        print(f"  research TERMINATED; phases closed by decision {applied['phases_closed'] or 'none'} "
              "(`phase status` lists their named gaps)")
    elif esc["kind"] == fs.EscalationKind.ROUND_STALL and applied:      # written by evidence_stall.retire_remaining
        print(f"  round {applied.get('round')}: retired {applied.get('retired') or 'none'}; dropped from the remediation "
              f"{applied.get('dropped') or 'none'}; the cycle counter stands (the next in-round FAIL raises again)")
    elif esc["decision"] == "accept-correction":                        # plan 0004: written by es.apply_correction
        print(printable(f"  correction applied: {applied}; the pause is lifted (`flow status` shows what is next)"))
        if applied.get("verb") == "release-witness":
            print(printable(f"  next: `verdict ingest --agent {applied.get('retry') or '<the later witness>'}` ingests the "
                            f"later witness on manifest {applied.get('manifest')} as its verdict"))
    elif esc["kind"] == fs.EscalationKind.BUDGET_ALARM and applied:
        print(printable(f"  thresholds raised: {applied.get('thresholds')}; nothing was refused"))
    elif esc["decision"] in fs.CLOSING_DECISIONS:
        print(f"  next: `phase close --by-decision {esc['id']}` closes phase {esc.get('phase')} with named gaps")
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def _manifest_opts(p: argparse.ArgumentParser) -> None:
    p.add_argument("--manifest", required=True, help="at least 12 hex chars of the manifest sha")
    add_corpus_opts(p)


def _register_brief_recheck(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("brief", help="the witness brief for an outstanding manifest")
    _manifest_opts(p)
    p.add_argument("--page", type=int, help="one page of a brief too large to land whole in a tool result")
    p.set_defaults(func=cmd_brief)
    # `recheck --manifest SHA` (the witness's Step 0) is a flag on the group parser; `recheck corpus` is its one verb.
    p = sub.add_parser("recheck", help="recheck --manifest SHA12 (the witness's Step 0) | recheck corpus (after a refresh)")
    inner = p.add_subparsers(dest="recheck_cmd", parser_class=type(p))
    p.add_argument("--manifest", help="at least 12 hex chars of the manifest sha")
    add_corpus_opts(p)
    p.set_defaults(parser=p, func=cmd_recheck)
    pc = inner.add_parser("corpus")
    add_corpus_opts(pc)
    pc.set_defaults(func=cmd_recheck_corpus)


def _register_territory(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("show")
    p.add_argument("--phase", required=True)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_territory_show)
    p = g.add_parser("propose")
    p.add_argument("--phase", required=True)
    p.add_argument("--from-verdict", help="accept the locating proposals an exit verdict recorded")
    p.add_argument("--label")
    p.add_argument("--sid")
    p.add_argument("--find")
    p.add_argument("--status", help="|".join(s.value for s in fs.ThreadStatus))
    p.add_argument("--claims", help="COVERED: the active claims that cover the thread, comma-separated")
    p.add_argument("--lead", help="BOUNDARY: the BOUNDARY-disposed lead whose absence claim bounds the thread")
    p.add_argument("--note")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_territory_propose)


def _register_phase(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("exit-request")
    p.add_argument("--phase", required=True)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_phase_exit_request)
    p = g.add_parser("status")
    p.add_argument("--phase")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_phase_status)
    p = g.add_parser("close")
    p.add_argument("--by-decision", required=True, help="the resolved escalation whose closing decision closes the phase")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_phase_close)
    p = g.add_parser("reopen")
    p.add_argument("--phase", required=True)
    p.add_argument("--reason", required=True, help="why the closed phase reopens (printed on the record)")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_phase_reopen)


def _register_escalation(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("show")
    p.add_argument("id")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_escalation_show)
    p = g.add_parser("list")
    p.add_argument("--resolved", action="store_true")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_escalation_list)
    p = g.add_parser("raise")
    p.add_argument("--kind", required=True, help="CLOSE_BY_DECISION (with --phase) | TERMINATE | STEER")
    p.add_argument("--phase")
    p.add_argument("--note")
    p.add_argument("--blocked", help="STEER: the step that is blocked (the refused command)")
    p.add_argument("--correction", help="STEER: " + " | ".join(fs.CORRECTION_VERBS))
    p.add_argument("--item", action="append", help="STEER correction: an item it applies to (repeatable)")
    p.add_argument("--successor", help="STEER finding-retire: the active finding that succeeds --item")
    p.add_argument("--manifest", help="STEER release-witness: the manifest sha (12 hex)")
    p.add_argument("--agent", help="STEER release-witness: the witness agent to pass over")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_escalation_raise)
    p = g.add_parser("resolve")
    p.add_argument("id")
    p.add_argument("--decision", required=True)
    p.add_argument("--answer", required=True, help="the user's answer, verbatim")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_escalation_resolve)


def register(sub: argparse._SubParsersAction) -> None:
    """Register brief, the recheck group, territory, phase, cycle-record and escalation."""
    _register_brief_recheck(sub)
    _register_territory(add_group(sub, "territory", "territory: show, propose"))
    _register_phase(add_group(sub, "phase", "phases: exit-request, status, close --by-decision, reopen"))
    p = sub.add_parser("cycle-record", help="the exit-cycle record the user sees on EXIT_STALL (--phase) or the round "
                                            "cycle record on ROUND_STALL (--round)")
    p.add_argument("--phase")
    p.add_argument("--round", type=int)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_cycle_record)
    _register_escalation(add_group(sub, "escalation", "escalations: show, list, raise, resolve"))


__all__: List[str] = ["register"]
