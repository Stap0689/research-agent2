#!/usr/bin/env python3
"""evidence_next.py -- `flow next`: the one printed command (plan 0006 D1; S2: the next step is printed, not read).

The dispatcher (what the orchestrator became under plan 0006) runs `flow next`, runs the command it prints, and runs
`flow next` again. The table below is the whole protocol as a decision table over the registry: first match wins, every
command is printed with the full script path and `--notebook <ID>` (tracker 0017 p-1), and the one documented branching
point is row 10 (ask more, or `flow next --closing` when the round's purpose is answered). R5: no command is printed
whose precondition the registry refutes (each row reads the predicate its build would refuse on), and no actor
judgment verb (`round eval`, `claim grade`, `lead dispose`, `claim import`, ...) is ever printed: those steps are
worker builds, and what no worker reaches is a STEER card for the user.

  row L   `witness.py loaded` while the methodology is not recorded as read (critical-core methodology-loaded)
  row 0   terminated or completeness certified -> write the deliverable, `verify-doc`
  row 1   an open escalation -> `escalation show E<lowest>`
  row 2   an OUTSTANDING manifest with a recorded death and no live sibling -> `manifest prompt <sha12>` (respawn)
  row 3   an OUTSTANDING blocking manifest (any role but a round sample) -> wait (or `verdict ingest --agent` for a
          stopped sibling the recorder never saw)
  row 4   remediation open, items unchanged since their FAIL -> `manifest build --remediate-job`
  row 5   remediation open, every item changed or contested -> `manifest build --remediate [--contest ...]`
  row 6   the REMEDIATE job was refused twice in a row -> the STEER hint (dead-end bar)
  row 7   CONTESTED items -> `manifest build --tiebreak`
  row 8   open round, an ask with no eval -> `manifest build --ask-job A<n>` (`--eval-only` when its claims committed)
  row 9   open round, an ASK job rejected claim rows -> `manifest build --ask-job A<n> --rejects J<k>`
  row 10  open round, every ask evaluated, under the cap -> `ask --prompt-file asks/A<next>.txt --cite` (the one
          alternative: `flow next --closing`)
  row 11  open round, closing or at the cap, leads to dispose (OPEN, or carried DEFERRED the round has not disposed
          again; every applied DISPOSE job shrinks that set) -> `manifest build --dispose-job`
  row 12  open round, nothing keeps it from closing -> `round close`
  row 13  open round, a close problem no worker reaches -> the STEER hint
  row 14  a closed round with no witness build -> `manifest build --round N`
  row 15  the phase has no frozen territory -> `phase exit-request --phase P` (the mapping exit)
  row 16  threads to chase -> `manifest build --cover-job P` while a thread is one no COVER job judged at this evidence
          (the claims stamp and territory sha; after the mapping exit and after every chase round closes); then, for what
          COVER left OPEN, `round open --phase P --purpose "chase: <thread>" [--carry L..]`; a thread still OPEN after
          two chase rounds -> the STEER hint (plan 0006 H3). `territory propose` is never printed
  row 17  3B with no falsification probe -> `round open --phase 3B --purpose "falsification probe: ..."`
  row 18  backed, probed, no premise_moved flag -> `phase exit-request --phase P` (the judging exit)
  row 19  the phase is CLOSED and a next phase exists -> `round open --phase <next> --purpose "<goal>"`
  row 20  every phase CLOSED, an item at the point of use unlocked -> `manifest build --finding F<n>`
  row 21  every phase CLOSED, the point of use locked -> `manifest build --critic`

A command that builds a manifest is followed by the spawn (the one page says how); a wait is printed as `flow status`
with the wait named under it. The recorder's job and verdict lines end with the same command (`next_line`).

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

import evidence_flow as fl
import evidence_flow_state as fs
import evidence_store as st
import evidence_territory as tt
import evidence_transcript as tr
import evidence_use as uz
import evidence_verdict as vd
import witness_state as ws
from evidence_flow_state import Role, id_order
from evidence_io import delimited, project_root
from evidence_schema import STATUS_ACTIVE, LeadDisposition
from evidence_store import Registry

EV = f"python3 {fs.SCRIPT}"
W = "python3 ~/projects/research-agent/control-plane/scripts/witness.py"
ASK_FILE = "asks/A{n}.txt"                  # the one file the dispatcher authors (row 10), relative to its launch dir
PURPOSE_CHASE = "chase: "
PURPOSE_PROBE = "falsification probe: Alexander's Question on the central claim"
PHASE_SEQUENCE = ("3A", "3B", "3C", "4")   # 3C only with an application context (methodology SKILL.md Phase 3C)
PHASE_GOALS = {
    "3A": "exploratory: map the territory on its own terms (no application framing)",
    "3B": "crystallization: falsifiable understanding of what 3A mapped",
    "3C": "application: the declared context against the crystallized understanding",
    "4": "synthesis: the findings the deliverable rests on",
}
REFUSED_STREAK_STEER = 2                    # refused BUILDS in a row on one item: the next step is the STEER hint, not a third build
CHASE_ROUNDS_STEER = 2                      # closed chase rounds on one thread still OPEN before the STEER hint (H3)
TEXT_CAP = None                             # a lead's or an eval field's text under row 10 prints whole (plan 0006 J): the next question is written from it
PURPOSE_CAP = 300                           # chars of a printed `round open --purpose` (a chase names a thread label)


class Step(NamedTuple):
    row: str                 # the table row ("L", "0".."21")
    state: str               # a short key tests assert on
    command: str             # the full command line
    why: str                 # one sentence
    inputs: Tuple[str, ...]  # lines printed under the command (an eval's fields, thin spots, a wait)
    alternative: Optional[str]
    section: str             # the OBSERVER-PROTOCOL section a refusal of this command belongs to
    manifest: bool           # the command builds a manifest: spawn after it


def _ev(nb: str, verb: str) -> str:
    return f"{EV} {verb} --notebook {nb}"


def _step(row: str, state: str, command: str, why: str, section: str, inputs: Tuple[str, ...] = (),
          alternative: Optional[str] = None, manifest: bool = False) -> Step:
    return Step(row, state, command, why, inputs, alternative, section, manifest)


STEER_NOTE_CAP = 600                        # chars of a printed STEER --note (the card shows the whole record; this is the command line)
STEER_BLOCKED_CAP = 300


def _steer(nb: str, row: str, state: str, blocked: str, note: str, section: str, inputs: Tuple[str, ...] = (),
           extra: str = "") -> Step:
    """The STEER hint: what is blocked and why, for the user (plan 0004 R2; the dispatcher never works around it). Both
    texts go through `_shell_text` (plan 0006 J, A-14/A-15): a note can carry a witness- or worker-written label (row 20
    embedded one raw, so `$(...)` or a backtick in a thread label ran when the dispatcher ran the line), and a note of
    the tool's own that quoted a verb in backticks lost it to the shell (row 18). `extra` is the tool's own flags
    (`--correction ...`), appended as written."""
    cmd = _ev(nb, f'escalation raise --kind STEER --blocked "{_shell_text(blocked, STEER_BLOCKED_CAP)}" '
                  f'--note "{_shell_text(note, STEER_NOTE_CAP)}"' + (f" {extra}" if extra else ""))
    return _step(row, state, cmd, f"a dead end on the dispatcher path: {note}", section, inputs)


def _shell_text(text: str, cap: int) -> str:
    """Witness- or worker-written text made safe inside a printed double-quoted argument: every character the shell
    expands there (`"`, `$`, a backtick, a backslash, `!`) becomes a space, whitespace collapses, the length is capped."""
    s = "".join(" " if ch in '"$`\\!' else ch for ch in str(text))
    s = " ".join(s.split())
    return s if len(s) <= cap else s[:cap] + " ..."


def _wait(nb: str, row: str, state: str, why: str, section: str, inputs: Tuple[str, ...] = ()) -> Step:
    return _step(row, state, _ev(nb, "flow status"), why, section, inputs)


# --------------------------------------------------------------------------- the phase


def phase_sequence(ws_state: Optional[dict]) -> List[str]:
    """3A, 3B, [3C], 4: 3C only when the witness state records an application context (methodology Phase 3C: skipped
    when none was declared)."""
    has_3c = bool((ws_state or {}).get("application_context"))
    return [p for p in PHASE_SEQUENCE if p != "3C" or has_3c]


def _phase_order(reg: Registry, ws_state: Optional[dict]) -> List[str]:
    """The run's phases in order: the sequence, plus any phase a round names that the sequence does not."""
    seq = phase_sequence(ws_state)
    extra = sorted({r["phase"] for r in reg.flow["rounds"].values()} - set(seq))
    return seq + extra


def current_phase(reg: Registry, ws_state: Optional[dict]) -> Optional[str]:
    """`P` (plan §3): the open round's phase; else the lowest phase (in order) with a round that is not CLOSED; else
    the next phase in the sequence that has no round yet; None when every phase is CLOSED."""
    n = reg.flow.get("open_round")
    if n is not None:
        return fl.round_record(reg, n)["phase"]
    order = _phase_order(reg, ws_state)
    with_rounds = {r["phase"] for r in reg.flow["rounds"].values()}
    for p in order:
        if p in with_rounds and not fs.phase_closed(reg.flow, p):
            return p
    for p in order:
        if p not in with_rounds and not fs.phase_closed(reg.flow, p):
            return p
    return None


# --------------------------------------------------------------------------- leads and jobs


def carry_leads(reg: Registry, next_round: int) -> Tuple[List[str], List[str]]:
    """(the leads the next `round open` carries, the DEFERRED leads it leaves for a later round). Carried: every active
    lead DEFERRED to `next_round` or earlier (locked or not: chasing a sampled DEFERRED lead is the `deferred-chased`
    path, tracker 0019 b-2) and every active OPEN lead whose round is CLOSED (a re-eval's thin-spot leads land in the
    FAILED ask's closed round, tracker 0020 c-1); only `round open --carry` reaches either."""
    carry: List[str] = []
    later: List[str] = []
    for lid, ld in sorted(reg.leads.items(), key=lambda kv: id_order(kv[0])):
        if ld.get("status") != STATUS_ACTIVE:
            continue
        d = ld.get("disposition") or {}
        kind = d.get("kind")
        if kind == LeadDisposition.DEFERRED:
            (carry if int(d.get("round") or 0) <= next_round else later).append(lid)
        elif kind == LeadDisposition.OPEN:
            rnd = reg.flow["rounds"].get(str(ld.get("round")))
            if rnd is not None and rnd["status"] == fs.ROUND_CLOSED:
                carry.append(lid)
    return carry, later


def _next_round_no(reg: Registry) -> int:
    return int((reg.flow.get("counters") or {}).get("R", 0)) + 1


def _purpose_arg(purpose: str) -> str:
    """The `--purpose` text as printed and so as recorded: a chase purpose carries a witness-written thread label
    (plan 0006 h-1), so it goes through `_shell_text`; `_chase_rounds` matches recorded purposes through it too."""
    return _shell_text(purpose, PURPOSE_CAP)


def _round_open(nb: str, reg: Registry, phase: str, purpose: str) -> Tuple[str, Tuple[str, ...]]:
    """The `round open` command with its `--carry` flags, and the lines naming what is carried or left deferred."""
    carry, later = carry_leads(reg, _next_round_no(reg))
    flags = "".join(f" --carry {lid}" for lid in carry)
    cmd = _ev(nb, f'round open --phase {phase} --purpose "{_purpose_arg(purpose)}"{flags}')
    lines: List[str] = []
    for lid in carry:
        ld = reg.leads[lid]
        d = ld.get("disposition") or {}
        lines.append(f"carry {lid} ({d.get('kind')}" + (f" to round {d.get('round')}" if d.get("round") else "")
                     + f"): {delimited(ld.get('text'), TEXT_CAP)}")
    if later:
        lines.append("deferred beyond this round, not carried: " + ", ".join(
            f"{lid} (round {(reg.leads[lid].get('disposition') or {}).get('round')})" for lid in later))
    if len(carry) > fs.ROUND_ASK_CAP - 1:      # plan 0006 F1 (G5 E-6): 8 carries met a 5-ask cap with no warning
        lines.append(f"{len(carry)} carried leads against an ask cap of {fs.ROUND_ASK_CAP}: the DISPOSE worker defers "
                     "what no ask of the round reaches, and the next round carries them again")
    return cmd, tuple(lines)


def refused_streak(reg: Registry, role: str, item: Optional[str] = None, by_result: bool = False) -> int:
    """How many of the latest BUILDS of this role (on this item, when given) were refused in a row, counted back from the
    most recent build; 0 when the most recent build applied anything. The dead-end bar of plan row 6: the first refused
    build is free, the second costs, and in place of a third build `flow next` prints the STEER hint
    (REFUSED_STREAK_STEER = 2). The shards of one build are one attempt (OBSERVER-PROTOCOL §3; plan 0006 K, G7 E3: eight
    sibling shards refused on one cause counted as eight refusals). A build is refused when a job of it was refused
    (procedurally, `refused`; with `by_result`, the COVER row of plan 0006 H3, result REFUSED) and no job of it applied.
    Skipped: jobs a re-read superseded (`superseded_by`), and every job ingested before the latest `continue` the user
    resolved (`fs.last_continue_at`): that `continue` restarts the count, so a STEER card never re-prints itself."""
    since = fs.last_continue_at(reg.flow)
    builds: List[Tuple[object, List[dict]]] = []
    for jid, j in fs.jobs_in_order(reg.flow):
        if j.get("role") != role or (item is not None and j.get("item") != item) or j.get("superseded_by"):
            continue
        if since and str(j.get("at") or "") <= since:
            continue
        build = ((reg.flow["manifests"].get(str(j.get("manifest"))) or {}).get("manifest") or {}).get("build") or j.get("manifest")
        if builds and builds[-1][0] == build:
            builds[-1][1].append(j)
        else:
            builds.append((build, [j]))
    streak = 0
    for _, jobs in reversed(builds):
        refused = any((j.get("result") == fs.JOB_REFUSED) if by_result else bool(j.get("refused")) for j in jobs)
        applied = any(j.get("result") in (fs.JOB_APPLIED, fs.JOB_PARTIAL) for j in jobs)
        if not refused or applied:
            break
        streak += 1
    return streak


def _reread_step(nb: str, reg: Registry, aid: str) -> Optional[Step]:
    """Row 8's re-read (plan 0006 K, G7 E1/E3): an ASK job on `aid` the recorder refused on procedure whose run was never
    re-read gets `verdict ingest --agent <id> --reread`, one at a time, earliest first. The reader may have changed since
    (G7: eight shards, 1,015,530 subagent tokens, refused by a reader that could not see a SubagentHandback); a re-read
    that refuses again records a new job and supersedes the old one, so each run is re-read once and nothing loops."""
    for jid, j in fs.jobs_in_order(reg.flow):
        if (j.get("role") == Role.ASK and j.get("item") == aid and j.get("refused") and not j.get("superseded_by")
                and not j.get("reread_of") and j.get("agent")):
            return _step("8", "ask-job-reread", _ev(nb, f"verdict ingest --agent {j['agent']} --reread"),
                         f"{jid} on {aid} was refused on procedure ({_shell_text(str(j['refused']), 160)}) and its run was "
                         "never re-read; a re-read applies the output if the reader now accepts it, else records the refusal "
                         "again and moves on", "section 3 step 3")
    return None


def _rejects_step(nb: str, reg: Registry, aid: str) -> Optional[Step]:
    """Row 9 over one ask (plan 0006 J): the earliest ASK job that still owes claim rows (`fl.rejects_to_rebuild`: rows
    rejected naming a stage spec, specs with neither row nor prune, a REFUSED shard's whole stage) gets a `--rejects`
    rebuild; a chain of REJECTS_CHAIN_MAX rebuilds that still owes rows is a dead end and prints a STEER naming the specs
    and the last problems (A-1: before J a rebuild's own re-rejects were never re-offered, a silent loss)."""
    found = fl.rejects_to_rebuild(reg, aid)
    if found is None:
        return None
    jid, owed, depth = found
    if depth >= fl.REJECTS_CHAIN_MAX:
        chain = fl.rebuild_chain(reg, jid)
        problems = "; ".join(f"spec {idx}: {why}" for idx, why in list(owed.items())[:4])
        return _steer(nb, "9", "steer-rejects-chain", f"manifest build --ask-job {aid} --rejects {jid}",
                      f"{len(owed)} spec(s) of {aid} still owe a claim row after {depth} rebuilds ({' <- '.join(chain)}); the "
                      f"last problems: {problems}", "section 2 step 4")
    why = f"{jid} still owes {len(owed)} claim row(s) on {aid}"
    if any("REFUSED" in w for w in owed.values()):
        why += " (the job was REFUSED, so its whole stage is rebuilt)"
    return _step("9", "ask-job-rejects", _ev(nb, f"manifest build --ask-job {aid} --rejects {jid}"),
                 why + "; a claims-only worker rebuilds them from the frozen stage with each spec's problem",
                 "section 2 step 4", manifest=True)



# --------------------------------------------------------------------------- outstanding manifests


def _siblings(rec: dict) -> List[Tuple[str, str]]:
    """The Explore transcripts that opened with this manifest's prompt (earliest first); [] when the transcript tree
    cannot be read (the step is then a plain wait)."""
    try:
        return tr.sibling_witnesses(fs.render_prompt(rec["manifest"]), rec.get("built_at"))
    except Exception:  # noqa: BLE001 -- a transcript tree problem is never a reason to print a wrong step
        return []


def _quiet(agent_id: str) -> bool:
    _, mtime = tr.transcript_state(agent_id)
    return mtime is not None and time.time() - mtime >= vd.SIBLING_QUIET_S


def _outstanding_step(nb: str, reg: Registry) -> Optional[Step]:
    """Rows 2 and 3 over the OUTSTANDING manifests, oldest build first: a dead witness with no live sibling is a respawn;
    a blocking manifest (not a round sample) is a wait, or an ingest when a sibling stopped and the recorder never saw
    it (its transcript quiet for SIBLING_QUIET_S)."""
    out = sorted(fl.outstanding(reg).items(), key=lambda kv: str(kv[1].get("built_at")))
    for sha, rec in out:
        m = rec["manifest"]
        dead = fs.died_agents(rec)
        live = [aid for aid, _ in _siblings(rec) if aid not in dead and fs.run_by_agent(reg.flow, aid) is None]
        if dead and not live:
            return _step("2", "respawn-dead-witness", _ev(nb, f"manifest prompt {sha[:12]}"),
                         f"manifest {sha[:12]} {m['role']} lost {len(dead)} witness(es) to INFRA_STOP and no other is running; "
                         "spawn a fresh one with the same prompt", "section 3 step 3", manifest=True)
    for sha, rec in out:
        m = rec["manifest"]
        if fs.is_sample(m):
            continue
        dead = fs.died_agents(rec)
        live = [aid for aid, _ in _siblings(rec) if aid not in dead and fs.run_by_agent(reg.flow, aid) is None]
        quiet = [aid for aid in live if _quiet(aid)]
        age = _age(rec.get("built_at"))
        if quiet:
            return _step("3", "ingest-stopped-sibling", _ev(nb, f"verdict ingest --agent {quiet[0]}"),
                         f"manifest {sha[:12]} {m['role']} built {age} ago has a witness ({quiet[0][:8]}) whose transcript has "
                         f"been quiet {int(vd.SIBLING_QUIET_S // 60)} minutes and whose stop the recorder never ingested",
                         "section 11 step 3")
        return _wait(nb, "3", "wait-manifest", f"manifest {sha[:12]} {m['role']} built {age} ago is outstanding; its "
                     "witness or worker is running (the recorder ingests its stop)", "section 3 step 3",
                     (f"wait: manifest {sha[:12]} {m['role']} built {age} ago" + (f"; {len(live)} transcript(s) running" if live else ""),))
    return None


def _age(iso: Optional[str]) -> str:
    from datetime import datetime, timezone  # noqa: PLC0415
    try:
        then = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "?"
    mins = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    return f"{mins // 60}h{mins % 60:02d}m"


def _in_outstanding(reg: Registry, ids: List[str]) -> Dict[str, str]:
    """{item: sha12} for the ids held by an OUTSTANDING manifest (a sample, since blocking ones were handled)."""
    held: Dict[str, str] = {}
    for sha, rec in fl.outstanding(reg).items():
        for iid in fl._scoped_ids(rec["manifest"]):
            if iid in ids:
                held[iid] = sha[:12]
    return held


# --------------------------------------------------------------------------- remediation and contested


def _remediation_step(nb: str, reg: Registry) -> Optional[Step]:
    """Rows 4-6 while a remediation is open (and the drop-remediation STEER when it holds only stuck items)."""
    if not reg.flow.get("remediation"):
        return None
    failed = sorted(fs.failed(reg.flow), key=id_order)
    stuck = fl.stuck_remediation(reg)
    if stuck and stuck == failed:
        items = " ".join(f"--item {i}" for i in stuck)
        return _steer(nb, "4", "steer-drop-remediation", "manifest build --remediate",
                      f"the open remediation holds only {stuck}, which no build can scope (every phase they belong to is "
                      "CLOSED and nothing at the point of use rests on them); the correction drops them with their hashes "
                      "recorded on the decision", "section 7", extra=f"--correction drop-remediation {items}")
    candidates, changed, contested, retired = fl.remediate_candidates(reg)
    candidates = {iid: h for iid, h in candidates.items() if iid not in stuck}
    if candidates:
        streak = refused_streak(reg, Role.REMEDIATE)
        ids = sorted(candidates, key=id_order)
        if streak >= REFUSED_STREAK_STEER:
            return _steer(nb, "6", "steer-remediate-job-refused",
                          "manifest build --remediate-job",
                          f"the REMEDIATE worker was refused {streak} times in a row over {ids}; read the refusals and the "
                          "workers' own commands (job show J<n>) before anything else", "section 3 step 3")
        why = (f"{len(ids)} FAILED item(s) {ids} are unchanged since their FAIL; the REMEDIATE worker re-reads each whole and "
               "proposes one fix per item")
        if streak == 1:
            why += " (the previous job was refused: this rebuild's refusal would cost)"
        return _step("4", "remediate-job", _ev(nb, "manifest build --remediate-job"), why, "section 4", manifest=True)
    scope = sorted(set(changed) | fl.successors(reg, changed) | set(contested), key=id_order)
    held = _in_outstanding(reg, scope)
    if held:
        return _wait(nb, "5", "wait-sample-holds-remediation", f"{sorted(held)} are in outstanding sample(s) "
                     f"{sorted(set(held.values()))}; `manifest build --remediate` waits for their verdict", "section 4",
                     tuple(f"wait: {iid} in sample {sha}" for iid, sha in sorted(held.items())))
    flags = "".join(f" --contest {iid}" for iid in sorted(contested, key=id_order))
    what = []
    if changed:
        what.append(f"{len(changed)} item(s) changed since their FAIL {changed}")
    if contested:
        what.append(f"{len(contested)} contested by a job {sorted(contested, key=id_order)}")
    if retired and not changed and not contested:
        what.append(f"every FAILED item {retired} is retired; the build judges the successors or settles")
    return _step("5", "remediate-witness", _ev(nb, f"manifest build --remediate{flags}"),
                 "; ".join(what) + ": a fresh witness judges them", "section 4", manifest=True)


# --------------------------------------------------------------------------- the open round


def _eval_inputs(reg: Registry, rnd: dict) -> Tuple[str, ...]:
    """What the next question is written from (plan row 10): the last ask's five eval fields and the thin-spot leads
    (the eval's and every OPEN lead of the round), never an answer sentence (R7)."""
    lines: List[str] = [f"round {rnd['n']} purpose: {delimited(rnd.get('purpose'), TEXT_CAP)}"]
    asks = [aid for aid in rnd["asks"] if reg.asks.get(aid, {}).get("status") == STATUS_ACTIVE]
    if asks:
        a = reg.get_ask(asks[-1])
        e = a.get("eval") or {}
        lines.append(f"last eval {a['id']} (recorded by {e.get('by') or 'the actor'}): sufficiency {delimited(e.get('sufficiency'), TEXT_CAP)}; "
                     f"grounding {delimited(e.get('grounding'), TEXT_CAP)}; contradiction {delimited(e.get('contradiction'), TEXT_CAP)}; "
                     f"phase fit {delimited(e.get('phase_fit'), 40)}")
        if e.get("misreadings"):
            lines.append(f"misreadings the worker named on {a['id']}: {len(e['misreadings'])} (the sample witness audits them)")
    thin: List[str] = []
    for aid in asks:
        thin += [lid for lid in (reg.asks[aid].get("eval") or {}).get("thin_spots") or [] if lid not in thin]
    carried_deferred: List[str] = []
    for lid, ld in sorted(reg.leads.items(), key=lambda kv: id_order(kv[0])):
        if ld.get("status") != STATUS_ACTIVE or lid in thin:
            continue
        kind = (ld.get("disposition") or {}).get("kind")
        carried = lid in (rnd.get("carry") or [])
        if kind == LeadDisposition.OPEN and (ld.get("round") == rnd["n"] or carried):
            thin.append(lid)
        elif kind == LeadDisposition.DEFERRED and carried and not fl.disposed_in_round(ld, rnd):
            carried_deferred.append(lid)       # plan 0006 F1 (G5 E-6): invisible at question time before
    for lid in thin:
        ld = reg.leads.get(lid)
        if ld is not None:
            lines.append(f"thin spot {lid} ({(ld.get('disposition') or {}).get('kind')}): {delimited(ld.get('text'), TEXT_CAP)}")
    for lid in carried_deferred:
        lines.append(f"thin spot {lid} (DEFERRED, carried; an ask of this round chases it, or the DISPOSE worker defers it "
                     f"again to a later round, locked or not): {delimited(reg.leads[lid].get('text'), TEXT_CAP)}")
    return tuple(lines)


def _ask_step(nb: str, reg: Registry, rnd: dict) -> Step:
    n = max([int(aid[1:]) for aid in reg.asks if aid[1:].isdigit()] + [0]) + 1
    probe = ""
    if str(rnd.get("purpose") or "").startswith("falsification probe") and not any(
            reg.asks[aid].get("probe") == fs.PROBE_FALSIFICATION for aid in rnd["asks"]):
        probe = f" --probe {fs.PROBE_FALSIFICATION}"
    cmd = _ev(nb, f"ask --prompt-file {ASK_FILE.format(n=n)}{probe} --cite")
    why = (f"write the next question into {ASK_FILE.format(n=n)} from the inputs below (the eval's failed check or a thin "
           "spot, never the next item on a list), then ask it; a broad enumeration under the `longer` persona can exceed "
           "the RPC response size (G6 X1), and a failed attempt still uses one of the round's ask slots")
    if probe:
        why = (f"write Alexander's Question into {ASK_FILE.format(n=n)}: what evidence would disprove the central claim, "
               "and is it in the corpus; the probe tag enters the ask's hash and card")
    return _step("10", "ask", cmd, why, "section 2 step 2", _eval_inputs(reg, rnd),
                 alternative=f"when this round's purpose is answered: {_ev(nb, 'flow next --closing')}")


def _closing_chosen(reg: Registry, rnd: dict) -> bool:
    """The dispatcher chose `--closing` already (plan 0006 J, G6 wrong-line #6): a DISPOSE job of this round applied
    after the round's latest ask, so the round is on its closing branch and `flow next` keeps it there without the flag
    being typed again (G6: a plain `flow next` after DISPOSE printed the next ask)."""
    n = rnd["n"]
    asked = max([str(reg.asks[aid].get("created_at") or "") for aid in rnd["asks"] if aid in reg.asks] or [""])
    for _, j in fs.jobs_in_order(reg.flow):
        if (j.get("role") == Role.DISPOSE and j.get("item") == f"R{n}" and j.get("result") in (fs.JOB_APPLIED, fs.JOB_PARTIAL)
                and str(j.get("at") or "") > asked):
            return True
    return False


def _open_round_step(nb: str, reg: Registry, rnd: dict, closing: bool) -> Step:
    """Rows 8-13 over the open round."""
    n = rnd["n"]
    closing = closing or _closing_chosen(reg, rnd)
    for aid in rnd["asks"]:
        a = reg.get_ask(aid)
        if a.get("status") != STATUS_ACTIVE or a.get("eval"):
            continue
        reread = _reread_step(nb, reg, aid)
        if reread is not None:
            return reread
        streak = refused_streak(reg, Role.ASK, aid)
        if streak >= REFUSED_STREAK_STEER:
            return _steer(nb, "8", "steer-ask-job-refused", f"manifest build --ask-job {aid}",
                          f"the ASK worker on {aid} was refused on {streak} builds in a row; read the refusals and the workers' "
                          "own commands (job show J<n>) before anything else; a continue on this card restarts the count and "
                          "the next step is the build", "section 3 step 3")
        if any(c.get("status") == STATUS_ACTIVE and (c.get("origin") or {}).get("ask") == aid for c in reg.claims.values()):
            # plan 0006 F3 (G5 E-4/E-5): the EVAL section was refused after the CLAIMS rows committed; a full rebuild
            # re-drafted and re-imported 38 A4 claims. The eval-only shard drafts nothing.
            return _step("8", "ask-job-eval-only", _ev(nb, f"manifest build --ask-job {aid} --eval-only"),
                         f"{aid} has committed claims and no eval (its EVAL section was refused); an eval-only worker "
                         "rebuilds the eval, nothing is re-drafted", "section 2 step 3", manifest=True)
        why = f"{aid} has no eval; the ASK worker evaluates the answer, names its misreadings and drafts its claims"
        if streak == 1:
            why += " (the previous job was refused: this rebuild's refusal would cost)"
        return _step("8", "ask-job", _ev(nb, f"manifest build --ask-job {aid}"), why, "section 2 step 3", manifest=True)
    for aid in rnd["asks"]:
        step = _rejects_step(nb, reg, aid)
        if step is not None:
            return step
    allowed, _why_not = fl.asks_allowed(reg)
    empty = not rnd["asks"] and not any(c.get("round") == n and c.get("status") == STATUS_ACTIVE for c in reg.claims.values())
    if allowed and (not closing or empty):
        return _ask_step(nb, reg, rnd)
    cands = fl.dispose_candidates(reg, rnd)
    if cands:
        streak = refused_streak(reg, Role.DISPOSE, f"R{n}")
        if streak >= REFUSED_STREAK_STEER:
            return _steer(nb, "11", "steer-dispose-job-refused", "manifest build --dispose-job",
                          f"the DISPOSE worker on round {n} was refused on {streak} builds in a row; read the refusals and the "
                          "workers' own commands (job show J<n>) before anything else; a continue on this card restarts the "
                          "count and the next step is the build", "section 3 step 3")
        why = f"round {n} holds {len(cands)} lead(s) to dispose {sorted(cands, key=id_order)}; the DISPOSE worker gives each one its disposition"
        if not allowed and not closing:
            why += f" (no ask choice: {_why_not}; a failed attempt X<n> uses an ask slot too)"
        if streak == 1:
            why += " (the previous job was refused: this rebuild's refusal would cost)"
        return _step("11", "dispose-job", _ev(nb, "manifest build --dispose-job"), why + "; then `flow next` keeps the closing branch (row 12)",
                     "section 2 step 5", manifest=True)
    problems = fl.close_problems(reg, rnd)
    if not problems and not empty:
        return _step("12", "round-close", _ev(nb, "round close"),
                     f"every ask of round {n} carries its eval and every lead is disposed", "section 2 step 6")
    if empty:
        return _steer(nb, "13", "steer-empty-round", "round close",
                      f"round {n} holds no ask and no claim and its cap is reached ({_why_not}); it can neither close nor ask",
                      "section 2 step 6")
    return _steer(nb, "13", "steer-close-problem", "round close",
                  f"round {n} cannot close and no worker reaches the problem(s): {'; '.join(problems)}",
                  "section 2 step 6", tuple(f"problem: {p}" for p in problems))


# --------------------------------------------------------------------------- between rounds


def _chase_rounds(reg: Registry, label: str) -> List[int]:
    """The CLOSED rounds whose purpose is `chase: <label>` as `_round_open` prints it, in order (row 16's two-rounds
    count)."""
    want = _purpose_arg(f"{PURPOSE_CHASE}{label}")
    return sorted(int(k) for k, rnd in reg.flow["rounds"].items()
                  if rnd["status"] == fs.ROUND_CLOSED and _purpose_arg(str(rnd.get("purpose") or "")) == want)


def _cover_step(nb: str, reg: Registry, phase: str, t: dict, todo: List[str]) -> Optional[Step]:
    """Row 16's COVER half (plan 0006 H3, user decision 2026-11-06): with threads COVER has not judged at this evidence,
    `manifest build --cover-job P`; a wait while a round sample holds part of its scope (the build would refuse on the
    clash); the STEER hint after two refused COVER jobs on this territory version. None when COVER has judged them all."""
    cands = fl.cover_candidates(reg, phase)
    if not cands:
        return None
    held = _in_outstanding(reg, sorted(fs.scope_ids(fl.cover_scope(reg, phase))))
    if held:
        return _wait(nb, "16", "wait-sample-holds-cover", f"{len(held)} item(s) of phase {phase} are in outstanding sample(s) "
                     f"{sorted(set(held.values()))}; `manifest build --cover-job {phase}` reads every claim of the phase and "
                     "waits for their verdict", "section 5 step 3",
                     tuple(f"wait: {iid} in sample {sha}" for iid, sha in sorted(held.items(), key=lambda kv: id_order(kv[0]))))
    streak = refused_streak(reg, Role.COVER, f"{phase}:v{t['version']}", by_result=True)
    if streak >= REFUSED_STREAK_STEER:
        return _steer(nb, "16", "steer-cover-job-refused", f"manifest build --cover-job {phase}",
                      f"the COVER worker on territory v{t['version']} of {phase} was refused {streak} times in a row; read "
                      "the refusals and the workers' own commands (job show J<n>) before anything else", "section 5 step 3")
    why = (f"territory v{t['version']} of {phase}: {len(todo)} thread(s) to chase or with stale backing, {len(cands)} not "
           "yet judged by a COVER worker at this evidence; it backs each from the claims the phase holds or leaves it "
           "OPEN for a chase round")
    if streak == 1:
        why += " (the previous job was refused: this rebuild's refusal would cost)"
    return _step("16", "cover-job", _ev(nb, f"manifest build --cover-job {phase}"), why, "section 5 step 3",
                 tuple(f"thread: {delimited(x, 120)}" for x in cands), manifest=True)


def _territory_step(nb: str, reg: Registry, phase: str) -> Optional[Step]:
    """Rows 15-18 for a phase with rounds and no open round."""
    t = fs.territory(reg.flow, phase)
    if t is None:
        return _step("15", "exit-mapping", _ev(nb, f"phase exit-request --phase {phase}"),
                     f"phase {phase} has no frozen territory; the first exit witness maps it from the corpus (it never closes "
                     "the phase)", "section 5 step 2", manifest=True,
                     alternative=f"when {phase} still has unexplored ground: " + _round_open(nb, reg, phase, PHASE_GOALS.get(phase, phase))[0])
    pending = fs.proposals(t)
    if pending:
        # plan 0006 K (K-9): a judging witness's locating proposals and a CRITIC's veins wait on the territory until
        # `territory propose --from-verdict` versions them as OPEN threads; no row printed that before
        by = sorted({str(p.get("by")) for p in pending.values()})[0]
        labels = sorted(k for k, p in pending.items() if str(p.get("by")) == by)
        kind = "CRITIC vein(s)" if any(p.get("vein") for p in pending.values() if str(p.get("by")) == by) else "locating proposal(s)"
        return _step("16", "territory-propose", _ev(nb, f"territory propose --phase {phase} --from-verdict {by}"),
                     f"{by} recorded {len(labels)} {kind} on phase {phase}; they enter territory v{t['version']} as OPEN "
                     "threads, then COVER backs them from the research's claims or a chase round follows", "section 5 step 3",
                     tuple(f"thread: {delimited(x, 120)}" for x in labels))
    chase = fs.threads_to_chase(t)
    stale = tt.stale_backing(reg, t)
    todo = chase + [x for x in stale if x not in chase]
    if todo:
        step = _cover_step(nb, reg, phase, t, todo)
        if step is not None:
            return step
        unbacked = fl.cover_unbacked(reg, phase)
        label = todo[0]
        why_open = unbacked.get(label) or "no graded claim of the phase to back it from"
        rounds = _chase_rounds(reg, label)
        if len(rounds) >= CHASE_ROUNDS_STEER:
            note = _shell_text(f"thread {label} of {phase} is still OPEN after chase rounds {rounds}; the COVER worker "
                               f"left it OPEN: {why_open}", 600)
            return _steer(nb, "16", "steer-thread-open", f"round open --phase {phase} (a third chase round)", note,
                          "section 5 step 3")
        cmd, lines = _round_open(nb, reg, phase, f"{PURPOSE_CHASE}{label}")
        why = (f"territory v{t['version']} of {phase}: the COVER worker left {len(todo)} thread(s) unbacked at this evidence; "
               f"chase this one in a round (its asks, cap {fs.ROUND_ASK_CAP}, aim at the thread; it may also register corpus "
               "claims with no ask), then COVER runs again")
        if rounds:
            why += f"; round(s) {rounds} chased it already"
        return _step("16", "round-chase", cmd, why, "section 5 step 3", (f"left OPEN: {delimited(why_open)}",) + lines)
    if phase == fs.CENTRAL_PHASE and not fs.probe_asks(reg.asks, fs.PROBE_FALSIFICATION, phase):
        cmd, lines = _round_open(nb, reg, phase, PURPOSE_PROBE)
        return _step("17", "round-probe", cmd, f"phase {phase} is the central-question phase and holds no falsification probe; "
                     "its judging exit refuses until one ask is tagged", "section 5 step 4", lines)
    use = uz.point_of_use(reg)
    flagged = uz.flagged_at_use(reg, use)
    if flagged:
        return _steer(nb, "18", "steer-premise-moved", f"phase exit-request --phase {phase}",
                      f"{flagged} are at the point of use and a premise of each was regraded since it was judged; "
                      "a claim affirm or a regrade is a judgment the dispatcher does not type", "section 4")
    return _step("18", "exit-judging", _ev(nb, f"phase exit-request --phase {phase}"),
                 f"every thread of {phase} is chased and backed" + (" and the falsification probe is recorded" if phase == fs.CENTRAL_PHASE else "")
                 + "; the judging exit witness judges the backing", "section 5 step 4", manifest=True)


def _vein_reopen_step(nb: str, reg: Registry) -> Optional[Step]:
    """Row 21's vein route (plan 0006 K, K-9): a CRITIC vein recorded as a proposal on a CLOSED phase's territory means
    that phase reopens; `_territory_step` then prints `territory propose --from-verdict`, COVER, the chase, the exit."""
    for phase, t in sorted((reg.flow.get("territory") or {}).items()):
        veins = [(k, p) for k, p in fs.proposals(t).items() if p.get("vein")]
        if veins and fs.phase_closed(reg.flow, phase):
            label, p = veins[0]
            reason = _shell_text(f"CRITIC {p.get('by')} found a vein: {label}", 300)
            return _step("21", "critic-vein-reopen", _ev(nb, f'phase reopen --phase {phase} --reason "{reason}"'),
                         f"CRITIC {p.get('by')} left completeness OPEN with {len(veins)} locating vein(s) on phase {phase}; "
                         "the phase reopens, the vein enters its territory as an OPEN thread, and COVER, the chase and the "
                         "judging exit run on it before the CRITIC runs again", "section 8 step 1",
                         tuple(f"vein: {delimited(k, 120)}" for k, _ in veins))
    return None


def _findings_step(nb: str, reg: Registry) -> Optional[Step]:
    """Row 20's FINDINGS job (plan 0006 K, K-10): once every phase is CLOSED and the claims changed since the last pass,
    a FINDINGS worker drafts the findings the deliverable rests on; the FINDING witness (row 20) then judges each."""
    if not fl.findings_pending(reg):
        return None
    streak = refused_streak(reg, Role.FINDINGS, "findings", by_result=True)
    if streak >= REFUSED_STREAK_STEER:
        return _steer(nb, "20", "steer-findings-job-refused", "manifest build --findings-job",
                      f"the FINDINGS worker was refused on {streak} builds in a row (it drafted nothing that applied); read the "
                      "refusals and the workers' own commands (job show J<n>) before anything else; a continue on this card "
                      "restarts the count and the next step is the build", "section 8 step 1")
    n = sum(1 for f in reg.findings.values() if f.get("status") == STATUS_ACTIVE)
    why = (f"every phase is CLOSED and the research holds {n} active finding(s) over claims that changed since the last "
           "FINDINGS pass; the FINDINGS worker drafts what the deliverable rests on from the graded claims (the FINDING "
           "witness judges each, then the CRITIC certifies completeness)")
    if streak == 1:
        why += " (the previous job was refused: this rebuild's refusal would cost)"
    return _step("20", "findings-job", _ev(nb, "manifest build --findings-job"), why, "section 8 step 1", manifest=True)


def _closed_phases_step(nb: str, reg: Registry) -> Step:
    """Rows 20-21 once every phase is CLOSED."""
    step = _vein_reopen_step(nb, reg) or _findings_step(nb, reg)
    if step is not None:
        return step
    use = uz.point_of_use(reg)
    gaps = uz.named_gap_items(reg)
    unlocked = [iid for iid in uz.unlocked_at_use(reg, use) if iid not in gaps]
    if unlocked:
        for fid, f in sorted(reg.findings.items(), key=lambda kv: id_order(kv[0])):
            if f.get("status") == STATUS_ACTIVE and set(uz.finding_use(reg, fid)) & set(unlocked):
                return _step("20", "finding-witness", _ev(nb, f"manifest build --finding {fid}"),
                             f"{fid} rests on unlocked item(s) {sorted(set(uz.finding_use(reg, fid)) & set(unlocked), key=id_order)}; "
                             "a FINDING witness judges it with them", "section 3", manifest=True)
        return _steer(nb, "20", "steer-unlocked-at-use", "manifest build --critic",
                      f"{unlocked} are at the point of use ({'; '.join(use[i][0] for i in unlocked[:8])}), unlocked, and no "
                      "active finding reaches them", "section 8 step 1")
    flagged = uz.flagged_at_use(reg, use)
    if flagged:
        return _steer(nb, "21", "steer-premise-moved", "manifest build --critic",
                      f"{flagged} are at the point of use and a premise of each was regraded since it was judged", "section 4")
    why = "every phase is CLOSED and every item at the point of use is locked; the CRITIC certifies completeness"
    last = next((v for _, v in reversed(fs.verdicts_in_order(reg.flow)) if v.get("role") == Role.CRITIC), None)
    if last is not None and reg.flow.get("completeness_certified") is None:
        why += (f" (the last CRITIC {last.get('id')} left it OPEN; its veins were routed as threads and chased, or none "
                "located, so it runs again over the changed evidence)")
    return _step("21", "critic", _ev(nb, "manifest build --critic"), why, "section 8 step 1", manifest=True)


# --------------------------------------------------------------------------- the table


def next_step(reg: Registry, ws_state: Optional[dict] = None, closing: bool = False) -> Step:
    """The one command to run next (module docstring): first match wins."""
    nb = str(reg.data.get("notebook"))
    flow = reg.flow
    if flow.get("terminated") or fs.certificate_stands(reg.data, reg.items_sha()):
        how = "the research is TERMINATED by a recorded decision" if flow.get("terminated") else "completeness is certified"
        return _step("0", "deliverable", _ev(nb, "verify-doc ~/projects/research-agent/library/findings/<topic>/<slug>-YYYY-MM-DD.md"),
                     f"{how}; write the findings (Write/Edit, citing locked findings only, the Accountability Record from "
                     "`report` appended line for line), then verify the document", "section 8 step 5")
    if ws_state is not None and "methodology_loaded" in ws_state and ws_state.get("methodology_loaded") is not True:
        return _step("L", "methodology", f"{W} loaded --notebook {nb}",
                     "the question methodology is not recorded as read: read methodology/SKILL.md (Phase 0, Phase 3) and "
                     "QUESTION-FRAMEWORKS.md in the skill's folder, then record it (the judging slices reach the workers in "
                     "their briefs)", "section 1 step 2")
    esc = reg.open_escalations()
    if esc:
        eid = sorted((e["id"] for e in esc), key=id_order)[0]
        return _step("1", "escalation", _ev(nb, f"escalation show {eid}"),
                     f"{eid} {fs.find_escalation(flow, eid)['kind']} is open: paste the card into your visible reply, ask the user "
                     "with its option list, record their answer verbatim with `escalation resolve`", "section 7")
    step = _outstanding_step(nb, reg)
    if step is not None:
        return step
    step = _remediation_step(nb, reg)
    if step is not None:
        return step
    live = fl.contested_live(reg)
    if live:
        return _step("7", "tiebreak", _ev(nb, "manifest build --tiebreak"),
                     f"{sorted(live, key=id_order)} are CONTESTED (a FAIL contradicted a prior PASS); one tiebreak witness settles "
                     "them", "section 4", manifest=True)
    n = flow.get("open_round")
    if n is not None:
        return _open_round_step(nb, reg, fl.round_record(reg, n), closing)
    unsampled = fl.unsampled_rounds(reg)
    if unsampled:
        return _step("14", "round-sample", _ev(nb, f"manifest build --round {unsampled[0]}"),
                     f"round {unsampled[0]} closed with no witness build; its calibration sample is non-blocking but not "
                     "optional", "section 3", manifest=True)
    phase = current_phase(reg, ws_state)
    if phase is None:
        step = _closed_phases_step(nb, reg)
    elif not fl.phase_rounds(reg, phase):
        cmd, lines = _round_open(nb, reg, phase, PHASE_GOALS.get(phase, phase))
        return _step("19", "round-open-phase", cmd, f"phase {phase} is next and has no round yet", "section 2 step 1", lines)
    else:
        step = _territory_step(nb, reg, phase)
    if step is not None and step.manifest and step.state in ("exit-mapping", "exit-judging", "finding-witness", "critic"):
        busy = sorted(sha[:12] for sha in fl.outstanding(reg))
        if busy:
            return _wait(nb, step.row, "wait-quiet", f"{step.state} needs a quiet registry and manifest(s) {busy} are "
                         "outstanding (a round's sample); wait for the recorder", step.section,
                         tuple(f"wait: manifest {sha} outstanding" for sha in busy))
    return step


# --------------------------------------------------------------------------- rendering


def render(step: Step) -> List[str]:
    lines = [f"next [row {step.row} {step.state}]: {step.why}", f"  {step.command}"]
    lines += [f"  {x}" for x in step.inputs]
    if step.manifest:
        lines.append("  then: one Explore subagent per manifest the build prints, its 3-line prompt verbatim and the spawn "
                     "line's model; wait for the recorder's line; then `flow next`")
    if step.alternative:
        lines.append(f"  or, {step.alternative}")
    lines.append(f"  reference: OBSERVER-PROTOCOL {step.section}")
    return lines


def as_json(step: Step) -> dict:
    return {"row": step.row, "state": step.state, "command": step.command, "why": step.why, "inputs": list(step.inputs),
            "alternative": step.alternative, "section": step.section, "manifest": step.manifest}


def session_state(nb: str) -> Optional[dict]:
    """What `flow next` reads beside the registry: the witness state (`methodology_loaded`, the output mode) with the
    notebook index entry's `application_context` laid over it (methodology Phase 3C runs only when one was declared; the
    index is where research-qa-gate records the scope). None when the notebook id is not one; an unreadable index is
    read as no entry."""
    if not ws.valid_notebook(nb):
        return None
    state = dict(ws.load_state(nb) or {})
    try:
        index = json.loads((project_root() / "observability" / "notebook-index.json").read_text(encoding="utf-8"))
        for entry in (index.get("notebooks") if isinstance(index, dict) else index) or []:
            if isinstance(entry, dict) and entry.get("notebook_id") == nb:
                for key in ("application_context", "output_mode", "central_question"):
                    if entry.get(key) and not state.get(key):
                        state[key] = entry[key]
    except (OSError, ValueError, AttributeError):
        pass
    return state


def next_line(root: Path, nb: str) -> str:
    """The `Next:` tail of the recorder's job and verdict lines (plan 0006 D1; tracker 0019 b-5): the one command `flow
    next` would print now, read from the registry at `root`; `flow next` itself when the registry cannot be read here."""
    try:
        with st.open_registry(root, write=False) as reg:
            step = next_step(reg, session_state(nb))
        return f"`{step.command}` ({step.why})"
    except Exception:  # noqa: BLE001 -- the line is a hint; the registry is the source
        return f"`{_ev(nb, 'flow next')}`"
