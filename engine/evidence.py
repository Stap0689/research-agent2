#!/usr/bin/env python3
"""evidence.py -- research-agent2 evidence CLI (plan 0002): dispatcher over the evidence modules.

  corpus     evidence_corpus_cli   dump, search (logged as S<n> beside a registry), locate (+ --batch)
  registry   evidence_claims       init, status, verify-chain, source set-role|set-group,
                                   claim add|import|draft|grade|absent|dispose-hit|count|split|retire|affirm|repremise|note,
                                   finding add|link|retire|edit, lead add|retire|dispose (import lint: evidence_lint)
  report     evidence_report       report [--round N | --phase P] [--json] (runs, tokens, first-pass rates, the record)
  views      evidence_render       render --view asklog|evidence-set|ledger|deliverable, verify-doc FILE
  flow       evidence_flow_cli     ask (+ ask show|coverage), round open|ask|eval|close|show, manifest build|show|prompt|void,
                                   verdict ingest|show, recheck corpus, flow status|sync-gate
  phase D    evidence_phase_cli    brief --manifest, recheck manifest --manifest, territory show|propose,
                                   phase exit-request|status|close, cycle-record, escalation show|list|raise|resolve
  alarms     evidence_alarm        BUDGET_ALARM after every ingest (plan 0004 A6): thresholds that prompt, never refuse

Every number a command prints is computed from the registry or the corpus; nothing is typed.

Exit codes (uniform across the plan; never 2, which argparse uses):
  0 ok      1 usage      3 precondition refused (missing, empty, incomplete, count-mismatched, zero-byte,
  unreadable, hash-mismatched or malformed corpus or registry; a failed fetch; a broken event chain;
  an internal error, which fails closed)      4 hits, ambiguous or partial locate, cannot grade absent,
  an import or verification with failures      5 absent-gradable (search) / no span (locate)

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import evidence_claims  # noqa: E402
import evidence_corpus_cli  # noqa: E402
import evidence_flow_cli  # noqa: E402
import evidence_phase_cli  # noqa: E402
import evidence_render  # noqa: E402
import evidence_report  # noqa: E402
from evidence_corpus import SpanError  # noqa: E402
from evidence_io import EXIT_REFUSED, EXIT_USAGE, DeadEnd, Refused, Usage, UsageParser, configure_stdout, run_main  # noqa: E402

REGISTRARS = (evidence_corpus_cli.register, evidence_claims.register, evidence_report.register,
              evidence_render.register, evidence_flow_cli.register, evidence_phase_cli.register)


def _span_error(exc: BaseException) -> int:
    """A find-phrase that is ambiguous (4), partial (4) or absent (5)."""
    print(str(exc), file=sys.stderr)
    return exc.exit_code  # type: ignore[attr-defined]


def _dead_end(exc: BaseException) -> int:
    """A refusal the procedure cannot clear (plan 0004 R2): print it, raise (or find) its STEER escalation and print the
    card for the user. Exit 3: the step itself did not run."""
    import traceback  # noqa: PLC0415
    import evidence_gate as gate  # noqa: PLC0415
    from evidence_io import printable  # noqa: PLC0415
    print(printable(f"REFUSED (dead end): {exc}"), file=sys.stderr)
    try:
        esc, card = gate.steer(exc)  # type: ignore[arg-type]
    except (Refused, Usage) as inner:
        print(printable(f"REFUSED: the STEER escalation could not be raised: {inner}"), file=sys.stderr)
        return EXIT_REFUSED
    except Exception:  # noqa: BLE001 -- inside the Refused branch: an internal error still exits 3, never 1
        traceback.print_exc()
        print("REFUSED: internal error while raising the STEER escalation (see traceback above)", file=sys.stderr)
        return EXIT_REFUSED
    print(f"{esc['id']} STEER OPEN: paste the card below, ask the user, then `escalation resolve {esc['id']}`.",
          file=sys.stderr)
    print(card)
    return EXIT_REFUSED


def build_parser() -> argparse.ArgumentParser:
    ap = UsageParser(prog="evidence.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", parser_class=UsageParser)
    for register in REGISTRARS:
        register(sub)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    """Dispatch through the shared exit-code ladder (evidence_io.run_main): Usage -> 1, SpanError ->
    its code, DeadEnd -> 3 with its STEER card raised (plan 0004), Refused -> 3, anything else -> 3 (fail closed)."""
    configure_stdout()
    ap = build_parser()
    args = ap.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        (getattr(args, "parser", None) or ap).print_help()
        return EXIT_USAGE
    return run_main(func, args, handlers=((DeadEnd, _dead_end), (SpanError, _span_error)))


if __name__ == "__main__":
    sys.exit(main())
