#!/usr/bin/env python3
"""SubagentStop: the research-agent2 witness verdict recorder (plan 0002 Phase D1).

When an Explore subagent stops, this hook peeks the first line of its transcript for the RA2-WITNESS brief
header. Every other stop (Claude Code's own agents, the calibrate witnesses, any Explore run that is not a
research-agent2 witness) is a strict no-op. For a witness it reads the agent's own files under
~/.claude/projects (evidence_transcript.read_witness, with the stop payload's paths and final message
cross-checked against them) and ingests the verdict into the notebook's canonical evidence registry
(evidence_verdict.ingest through evidence_gate.transition), which saves the registry and rewrites the
witness-state gate. The session runs no command and supplies no argument.

EVERY stopped witness is ingested (T-0002-c-2): one that stopped early, answered prose, shows no proof of read (plan
0005: every frozen brief page and a CLEAN RA2-RECHECK line in its tool results) or was spawned off the witness model
pin is recorded as a REFUSED FAIL that judges nothing, its refusal naming what the transcript shows (plan 0004 A4: its
first refusal in a row on its scope costs no exit FAIL or cycle), so a stop never leaves its manifest open for a
second, friendlier witness. The one exception is an INFRA_STOP (plan 0004 A4): a witness killed by an infrastructure
error is recorded as a death and its manifest stays OUTSTANDING for a retry with the same prompt. A stop the registry
refuses outright (the prompt is not the exact render, the manifest is already judged or VOID, an earlier sibling is
not ingested, the registry is paused by an open escalation other than BUDGET_ALARM or STEER) is reported and nothing is
written; `evidence.py verdict ingest --agent ID` is the manual path once the cause is fixed. A dead end (plan 0004 R2:
an earlier sibling whose transcript cannot be read) raises a STEER escalation, which is written, and the message
names it. The hook never blocks a stop: exit 0, no decision.
The one output is a `systemMessage` line; the session reads the outcome with `evidence.py flow status`.

LIMIT (same-user, as calibrate-provenance.py documents for its domain): the hook executes the control-plane
modules as they are on disk at stop time, and those modules honour the session's RA_EVIDENCE_DIR,
RESEARCH_AGENT_HOME and WITNESS_STATE_DIR (tests need them; Phase E denies them for schema-2 sessions,
T-0002-c-3). The transcript tree itself is fixed (home from the password database, no override).
"""

import json
import os
import pwd
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
SCRIPTS = HOME / "projects" / "research-agent" / "control-plane" / "scripts"
TAG = "research-agent2 recorder"


def record(data: dict) -> Optional[str]:
    """One SubagentStop payload in, the one line to show out (None for a stop that is no witness)."""
    sys.path.insert(0, str(SCRIPTS))
    import evidence_flow_state as fs
    import evidence_transcript as tr

    head = fs.parse_prompt(tr.peek_prompt(Path(str(data.get("agent_transcript_path") or ""))))
    if not head:
        return None
    import evidence_gate as gate
    import evidence_verdict as vd
    import witness_state
    from evidence_io import DeadEnd, Refused, Usage, printable

    aid = str(data.get("agent_id") or "")
    sha12, nb = head["manifest"], head["notebook"]
    if not witness_state.valid_notebook(nb):
        return printable(f"{TAG}: witness {aid[:8]} names notebook {nb!r}, not a NotebookLM id; nothing was recorded.")
    try:
        run = tr.read_witness(aid, data)
        # A witness that already ran is ingested while only a BUDGET_ALARM is open (plan 0004 A6).
        _, v = gate.transition(gate.canonical_root(nb), lambda reg, corpus: vd.ingest(reg, corpus, run), corpus=True,
                               ignore=fs.INGEST_IGNORES)
    except DeadEnd as exc:                          # plan 0004 R2: a dead end becomes a STEER card, never a lost run
        return printable(_dead_end_line(exc, aid, sha12, nb))
    except (Refused, Usage) as exc:
        return printable(f"{TAG}: witness {aid[:8]} on manifest {sha12} NOT ingested: {exc}. Nothing was written; once "
                         f"the cause is fixed run `evidence.py verdict ingest --agent {aid} --notebook {nb}`.")
    if v.get("stop_class") == tr.STOP_INFRA:        # plan 0004 A4 (d-9): a dead witness is no verdict
        return printable(f"{TAG}: INFRA_STOP: witness {aid[:8]} on manifest {sha12} died ({v.get('error')}); no verdict "
                         f"was recorded and the manifest released for a retry (still OUTSTANDING). Spawn a fresh witness "
                         f"with the same prompt: `evidence.py manifest prompt {sha12} --notebook {nb}`.")
    root = gate.canonical_root(nb)
    if v.get("kind") == "job":                      # plan 0006: a worker's output was applied as data, never a verdict
        return printable(_job_line(v, nb, root))
    return printable(_verdict_line(v, aid, sha12, nb, root))


def _job_line(j: dict, nb: str, root: Path) -> str:
    """The one line for an ingested worker job (plan 0006 A5), rendered by the worker module so the CLI's `verdict
    ingest` prints the same; it ends with `flow next`'s command (plan 0006 D1)."""
    import evidence_worker as wk
    return f"{TAG}: {wk.job_line(j, nb, root=root)}"


def _next_line(root: Path, nb: str) -> str:
    """`flow next`'s command, read from the saved registry (plan 0006 D1: the next step is printed, not read)."""
    import evidence_next as nx
    return nx.next_line(root, nb)


def _dead_end_line(exc: Exception, aid: str, sha12: str, nb: str) -> str:
    """Raise the dead end's STEER card (plan 0004 R2) and say so, or say why it could not be raised."""
    import evidence_gate as gate
    from evidence_io import Refused, Usage
    try:
        esc, _card = gate.steer(exc, render=False)
    except (Refused, Usage) as inner:
        return (f"{TAG}: witness {aid[:8]} on manifest {sha12} NOT ingested (dead end: {exc}); the STEER escalation could "
                f"not be raised: {inner}.")
    return (f"{TAG}: witness {aid[:8]} on manifest {sha12} NOT ingested: dead end ({exc}). {esc['id']} STEER raised: run "
            f"`evidence.py escalation show {esc['id']} --notebook {nb}`, paste the card and ask the user.")


def _verdict_line(v: dict, aid: str, sha12: str, nb: str, root: Optional[Path] = None) -> str:
    """The one line for an ingested verdict: outcomes, cost, the refusal and its cost, threads, and what to run next
    (`flow next`'s command when `root` names the registry directory, plan 0006 D1)."""
    tally = dict(Counter(o["outcome"] for o in v["outcomes"].values()))
    line = f"{TAG}: {v['id']} {v['role']} {v['result']} ingested from witness {aid[:8]} (manifest {sha12}): {tally}"
    if v.get("subagent_tokens") is not None:        # plan 0003 C5: the transcript's own cost, the figure `report` sums
        line += f"; {v['subagent_tokens']:,} subagent tokens"
    if v.get("model_observed"):                     # plan 0005 A5: the model the witness's own records name
        line += f"; model {v['model_observed']}"
    if v.get("refused"):
        cost = ("costs no exit FAIL or cycle (its first refusal in a row)" if v.get("free_refusal") else
                "is a second refusal in a row on its scope, so it costs its cycle and an exit FAIL")
        line += (f". Recorded as REFUSED ({v.get('stop_class') or 'PROCEDURAL'}) because {v['refused']}; it judged "
                 f"nothing and {cost}. Rebuild the manifest and spawn a fresh witness")
    if v.get("threads"):
        line += f"; threads {dict(Counter(o['outcome'] for o in v['threads'].values()))}"
    if v.get("proposals"):
        line += f"; locating proposals {len(v['proposals'])}"
    if v["result"] == "PASS":
        line += (f". Record it: `witness.py verdict --notebook {nb} --phase {v.get('phase')} --result PASS "
                 f"--from-agent {aid}`" if v["role"] != "CRITIC" else
                 f". Completeness certified; record it: `witness.py completeness --notebook {nb} --result CLEAN "
                 f"--from-agent {aid}`")
    else:
        line += f". Next: {_next_line(root, nb) if root is not None else f'`evidence.py flow next --notebook {nb}`'}."
    return line


def main() -> None:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or data.get("hook_event_name") != "SubagentStop" \
            or data.get("agent_type") != "Explore":
        return
    try:
        message = record(data)
    except Exception as exc:  # noqa: BLE001 -- record nothing; say so, since a witness may have stopped
        message = (f"{TAG} errored ({type(exc).__name__}: {exc}); nothing was recorded. If this was a research-agent2 "
                   "witness, ingest it by hand with `evidence.py verdict ingest --agent <id>` and report the error to "
                   "the user.")
    if message:
        print(json.dumps({"systemMessage": message}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 -- never disturb a subagent stop, but never vanish silently either
        print(f"{TAG}: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(0)
