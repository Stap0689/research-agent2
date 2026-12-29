#!/usr/bin/env python3
"""evidence_verdict.py -- verdict ingest (plan 0002 Phase C3; split out of evidence_flow in Phase D, T-0002-c-R2).

One stopped witness (`evidence_transcript.WitnessRun`) in; the registry's flow block moved once,
atomically, with every entry recomputed: a PASS locks exactly the scoped hash, a FAIL with re-locating
evidence puts the item into remediation, a FAIL on a locked unchanged item raises a LOCK_DISPUTE and
leaves the item exactly as it was, a stale hash or a stale corpus pin changes nothing.

Phase D rules. Once the prompt is proven to be the exact render of an OUTSTANDING manifest, EVERY stopped
witness is ingested: a witness that stopped early, answered prose, shows no proof of read (plan 0005 A2: every
frozen brief page and a CLEAN RA2-RECHECK line in its tool results), was spawned off the witness model pin (A5), or
whose stop payload does not match its files is recorded as a FAIL with the refusal named (`refused`), so a stop never leaves a manifest open for a second, friendlier witness
(T-0002-c-2). The earliest-started witness on a manifest is its verdict: a later one is refused until the
earlier is ingested, and then refused because the manifest is judged. An item FAILed by ITEM_STALL_AT
remediation witnesses, EXIT_STALL_AT consecutive exit FAILs, and a FAIL on a frozen BOUNDARY thread escalate
to the user. Exit verdict #1 freezes the territory; a clean exit build closes the phase; a CRITIC CLEAN with
no locating vein certifies completeness.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import time
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

import evidence_alarm as alarm
import evidence_escalation as es
import evidence_flow as fl
import evidence_flow_state as fs
import evidence_stall as stall
import evidence_territory as tt
import evidence_text as et
import evidence_transcript as tr
import evidence_use as uz
import evidence_worker as wk
import witness_state as ws
from evidence_corpus import Corpus
from evidence_flow_state import INGESTED, OUTSTANDING, VOID, EscalationKind, Outcome, Reason, Role
from evidence_io import DeadEnd, Refused, now
from evidence_prepare import relocate_segments
from evidence_schema import Grade, is_locked
from evidence_store import Registry
from evidence_transcript import WitnessRun


def _fail_problem(corpus: Corpus, entry: dict) -> Optional[str]:
    """Why a FAIL (or a dispute) is invalid, or None: a closed reason, a note for OTHER, and evidence
    that re-locates (required for corpus-text reasons)."""
    try:
        reason = Reason.parse(str(entry.get("reason") or ""), "reason")
    except ValueError as exc:
        return str(exc)
    if reason == Reason.OTHER and not str(entry.get("note") or "").strip():
        return "reason OTHER requires a note"
    evidence = entry.get("evidence")
    if evidence is not None and not isinstance(evidence, dict):
        return "evidence must be an object with a segments list"
    n, problem = relocate_segments(corpus, (evidence or {}).get("segments"))
    if problem:
        return "evidence " + problem
    if reason in fs.EVIDENCE_REASONS and n == 0:
        return f"{reason} is a claim about corpus text and carries no evidence segment"
    return None


def _hash_binds(echoed: object, full: str) -> bool:
    """A verdict entry's hash names `full`: the full hash, or exactly the prefix the brief printed (F5 dry run)."""
    return isinstance(echoed, str) and (echoed == full or (len(echoed) == fs.SHOWN_HASH_LEN
                                                           and full.startswith(echoed)))


def _independent_passes(reg: Registry, iid: str, h: str) -> Set[str]:
    """The distinct agents whose ingested verdicts PASSed item iid at hash h."""
    agents = set()
    for v in reg.flow["verdicts"].values():
        o = v["outcomes"].get(iid)
        if o and o.get("hash") == h and o.get("outcome") in (Outcome.LOCKED, Outcome.PASS_RECORDED):
            agents.add(v["agent"])
    return agents


# --------------------------------------------------------------------------- the header: which manifest, which witness


def manifest_for_prompt(reg: Registry, prompt: str) -> Tuple[dict, dict]:
    """The manifest record a witness prompt names, proven by the exact prompt render: (record, manifest).
    Refused for a prompt that is not an RA2-WITNESS brief, an edited render, a VOID manifest, one that
    already has its verdict, or one whose phase has since been closed."""
    head = fs.parse_prompt(prompt)
    if not head:
        raise Refused("the witness's prompt is not an RA2-WITNESS brief")
    rec = fl.find_manifest(reg, head["manifest"])
    m = rec["manifest"]
    if fs.prompt_key(prompt) != fs.render_prompt(m):
        raise Refused("the witness's prompt is not the exact render for its manifest (edited or hand-built)")
    if rec["status"] == VOID:
        raise Refused(f"manifest {m['sha'][:12]} is VOID ({rec.get('void_reason')}): the corpus it named was rechecked "
                      "after it was built; rebuild and run a fresh witness")
    if rec["status"] != OUTSTANDING:
        had = f"job {rec['job']}" if rec.get("job") else f"verdict {rec['verdict']}"
        raise Refused(f"manifest {m['sha'][:12]} already has {had}")
    if m.get("phase") and fs.phase_closed(reg.flow, m["phase"]):
        raise Refused(f"phase {m['phase']} is closed; no later witness reopens it")
    return rec, m


SIBLING_QUIET_S = 300.0     # an earlier sibling read as INFRA_STOP is dead only once its transcript is this quiet


def _earlier_siblings(reg: Registry, run: WitnessRun, rec: dict) -> List[str]:
    """The agents that stopped on the same manifest (same exact prompt), started before this run, are not ingested and
    are not recorded as dead, earliest first."""
    dead = fs.died_agents(rec)
    out = []
    for aid, started in tr.sibling_witnesses(run.prompt, rec.get("built_at")):
        if aid == run.agent_id:
            break
        if aid not in dead and fs.run_by_agent(reg.flow, aid) is None \
                and (started, aid) < (str(run.started or ""), run.agent_id):
            out.append(aid)
    return out


def _earlier_sibling(reg: Registry, run: WitnessRun, rec: dict) -> Optional[str]:
    """An agent that stopped on the same manifest, started earlier, is not ingested and did not die: it, not this run,
    is the manifest's verdict (T-0002-c-2). A witness recorded as dead (plan 0004 A4) is no verdict."""
    earlier = _earlier_siblings(reg, run, rec)
    return earlier[0] if earlier else None


def _record_run_death(rec: dict, m: dict, run: WitnessRun, by: str) -> dict:
    """Record a witness the infrastructure killed (plan 0004 A4) on its manifest record: who, when, the error, what it
    cost, and whether it had begun judging (its `brief` call succeeded: then it counts as a run, pyreview A
    Security-Ops)."""
    return fs.record_death(rec, agent=run.agent_id, by=by, cause=fs.DEATH_INFRA, error=run.infra_error or "",
                           briefed=bool(tr.invocations(run.tool_calls, "brief", m["sha"][:12], run.session)),
                           started=run.started,
                           subagent_tokens=(run.usage or {}).get("subagent_tokens"),
                           transcript_sha256=run.transcript_sha256, model_observed=run.model_observed)


def _quiet(mtime: Optional[float]) -> bool:
    return mtime is not None and time.time() - mtime >= SIBLING_QUIET_S


def _note_sibling_deaths(reg: Registry, run: WitnessRun) -> List[str]:
    """Before a verdict is judged: every earlier, un-ingested sibling on its manifest whose own transcript shows an
    INFRA_STOP and has been quiet for SIBLING_QUIET_S is recorded as dead (its own stop was never recorded: d-9, the
    G2 F7 retry), so the earliest-witness rule passes over it. A quiet sibling whose records cannot be read
    (`tr.Unreadable`: corrupt or half-written) is a dead end only the user may release (DeadEnd, `release-witness`). Any
    other refusal of the sibling (a symlink, a shadowing Explore definition, not a sidechain) is an integrity signal
    and refuses this ingest outright (pyreview A Security-Ops / Correctness). Returns the agents recorded as dead."""
    try:
        rec, m = manifest_for_prompt(reg, run.prompt)
    except Refused:
        return []                                      # `_header` refuses it with the reason
    noted = []
    for aid in _earlier_siblings(reg, run, rec):
        try:
            sib = tr.read_witness(aid)
        except tr.Unreadable as exc:
            if not _quiet(tr.transcript_state(aid)[1]):
                raise Refused(f"witness {aid} on manifest {m['sha'][:12]} started before agent {run.agent_id} and its "
                              f"transcript does not read yet ({exc}); it may still be writing. Ingest it once it stops "
                              f"(`verdict ingest --agent {aid}`)") from exc
            raise DeadEnd(f"witness {aid} stopped on manifest {m['sha'][:12]} before agent {run.agent_id} and its "
                          f"transcript cannot be read ({exc}); the earliest witness is the manifest's verdict, so no "
                          "later witness on it can be ingested", blocked=f"verdict ingest --agent {run.agent_id}",
                          correction={"verb": "release-witness", "manifest": m["sha"][:12], "agent": aid,
                                      "retry": run.agent_id,
                                      "effect": f"record {aid} as no verdict of {m['sha'][:12]}; then `verdict ingest "
                                                f"--agent {run.agent_id}` ingests the later witness as its verdict"},
                          phase=m.get("phase")) from exc
        except Refused as exc:
            raise Refused(f"witness {aid} on manifest {m['sha'][:12]} started before agent {run.agent_id} and its "
                          f"transcript is refused as a witness ({exc}); that is an integrity problem, not a dead end, "
                          "and no later witness on the manifest is ingested until the user has looked at it") from exc
        if sib.stop_class != tr.STOP_INFRA or not _quiet(sib.transcript_mtime) or _model_problem(reg, sib):
            break                     # a real, still running or mis-spawned earlier witness: `_header` refuses
        _record_run_death(rec, m, sib, "sibling scan")
        noted.append(aid)
    return noted


def _binding_problem(m: dict, w: dict) -> Optional[str]:
    """Why the verdict JSON does not bind to its manifest (sha, nonce, role), or None."""
    if w.get("manifest_sha") != m["sha"] or w.get("nonce") != m["nonce"] or w.get("role") != m["role"]:
        return "the verdict JSON does not bind to its manifest (manifest_sha, nonce and role must match)"
    if not isinstance(w.get("items", []), list) or not isinstance(w.get("lock_disputes", []), list):
        return "verdict items and lock_disputes must be lists"
    return None


def proof_of_read(run: WitnessRun, m: dict, frozen: Optional[dict]) -> dict:
    """What the witness's tool results show it read (plan 0005 A2), whatever its commands looked like: the brief pages
    whose marker pair stands in the output of a command that ran `brief --manifest <sha12>` (or in the file Claude
    Code persisted that output to, as the witness read it back) with a footer hash equal to the one frozen for that
    page at build (`frozen`, the manifest record's `brief`: a page the witness printed itself, or whose total it
    rewrote, matches nothing), and every RA2-RECHECK line for this manifest in the output of a command that ran
    `recheck --manifest <sha12>`. Markers anywhere else count for nothing. Stored on every verdict."""
    sha12 = m["sha"][:12]
    briefs = tr.invocations(run.tool_calls, "brief", sha12, run.session)
    rechecks = tr.invocations(run.tool_calls, "recheck", sha12, run.session)
    proof = {"frozen": bool(frozen)}
    proof.update(_pages_read(briefs, sha12, frozen))
    proof.update(_recheck_summary(rechecks, sha12))
    return proof


def _pages_read(briefs: list, sha12: str, frozen: Optional[dict]) -> dict:
    """The brief half of the proof (T-0005-a-R1): which pages the brief invocations' outputs (and their persisted
    read-backs) carry with a sound marker pair, which of those match the frozen footer hashes, and what Claude Code
    persisted. Without a frozen brief (a manifest built before plan 0005) the totals the headers name are diagnosed
    and no page is accepted (`_brief_problem`)."""
    joined = "\n".join(t for inv in briefs for t in (inv.output, inv.read_back or ""))
    seen = fs.pages_seen(joined, sha12) if joined else {}
    sound = {k: pg for k, pg in seen.items() if pg["body_ok"]}
    if frozen:                             # `total` is a one-element list so both arms return the same shape
        total, want = [int(frozen["pages"])], list(frozen["hashes"])
        read = sorted(k for k, pg in sound.items() if k <= len(want) and pg["hash"] == want[k - 1])
    else:
        total, read = sorted(fs.page_totals(joined, sha12)), sorted(sound)
    return {"brief_invocations": [_shown(inv.command) for inv in briefs],
            "pages_total": total, "pages_seen": read,
            "pages_not_frozen": sorted(k for k in sound if k not in read) if frozen else [],
            "pages_bad_hash": sorted(k for k, pg in seen.items() if not pg["body_ok"]),
            "persisted": [{"size": inv.persisted_size, "read_back_chars": len(inv.read_back or "")}
                          for inv in briefs if inv.persisted]}


def _recheck_summary(rechecks: list, sha12: str) -> dict:
    """The recheck half of the proof (T-0005-a-R1): every RA2-RECHECK line for this manifest in the recheck
    invocations' outputs, the first one that is not CLEAN, and the first output line (what a refusal quotes when no
    RA2-RECHECK line is there)."""
    lines = [line.strip() for inv in rechecks for line in inv.output.splitlines() if _recheck(line, sha12)]
    return {"recheck_invocations": [_shown(inv.command) for inv in rechecks],
            "recheck_lines": lines[:3],
            "recheck_changed": next((line for line in lines if _recheck(line, sha12) != "CLEAN"), None),
            "recheck_first_line": next((_shown(inv.output.strip().splitlines()[0]) for inv in rechecks
                                        if inv.output.strip()), None)}


def _recheck(line: str, sha12: str) -> Optional[str]:
    """The result an RA2-RECHECK line for this manifest reads (CLEAN, CHANGED, DRIFT), or None for any other line."""
    parsed = fs.parse_recheck(line)
    return parsed[1] if parsed and parsed[0] == sha12 else None


def _shown(text: str, width: int = 120) -> str:
    """A witness command or output line as a refusal quotes it: one line, at most `width` characters."""
    one = " ".join(str(text).split())
    return one if len(one) <= width else one[:width - 3] + "..."


def read_problem(p: dict) -> Optional[str]:
    """Why the proof of read falls short, naming what the transcript shows (plan 0005 A3): the finding first, then the
    commands that ran (a card or a recorder line may cut the end), or None."""
    return _brief_problem(p) or _recheck_problem(p)


def _brief_problem(p: dict) -> Optional[str]:
    briefs = p["brief_invocations"]
    if not briefs:
        return "brief: absent (no command in the transcript ran `evidence.py brief --manifest` for this manifest)"
    ran = f"{len(briefs)} invocation(s): {'; '.join(briefs[:3])}"
    persisted = "; ".join(f"persisted by Claude Code ({x['size']}), "
                          + (f"read back through Read: {x['read_back_chars']:,} chars" if x["read_back_chars"]
                             else "never read back") for x in p["persisted"])
    persisted = f" ({persisted})" if persisted else ""
    if len(p["pages_total"]) > 1:
        return f"brief: its pages name different totals {p['pages_total']}; {ran}"
    if not p["pages_total"]:
        return f"brief: no page marker for this manifest in its output{persisted}; {ran}"
    total = p["pages_total"][0]
    missing = [k for k in range(1, total + 1) if k not in p["pages_seen"]]
    if missing:
        notes = (f"; body hash does not match the footer on {p['pages_bad_hash']}" if p["pages_bad_hash"] else "") + \
                (f"; {p['pages_not_frozen']} differ from the brief frozen for this manifest at build"
                 if p.get("pages_not_frozen") else "")
        return f"brief: pages seen {p['pages_seen']} of {total}, missing {missing}{notes}{persisted}; {ran}"
    if not p.get("frozen"):
        return f"brief: manifest has no frozen brief (built before plan 0005), so no page can be proven; rebuild it; {ran}"
    return None


def _recheck_problem(p: dict) -> Optional[str]:
    rechecks = p["recheck_invocations"]
    if not rechecks:
        return "recheck: absent (no command in the transcript ran `evidence.py recheck --manifest` for this manifest)"
    ran = f"{len(rechecks)} invocation(s): {'; '.join(rechecks[:3])}"
    if not p["recheck_lines"]:
        return f"recheck: no RA2-RECHECK line for this manifest in its output (first line {p['recheck_first_line']!r}); {ran}"
    if p.get("recheck_changed"):
        return f"recheck: {p['recheck_changed']!r}: the scope changed since the manifest was built, nothing it judged stands; {ran}"
    return None


def _model_problem(reg: Registry, run: WitnessRun) -> Optional[str]:
    """The spawn's `model`, and the model the sidechain ran on, against the run's witness model pin (plan 0005 A5, R4):
    the spawn carries the pin exactly or, without a pin, no model; with a pin, every model the witness's records name
    is of the pin's family (`claude-<pin>-...`), so an alias remap or a fallback model is no pinned witness."""
    pin = fs.witness_model(reg.flow)
    if pin is None and run.spawn_model is not None:
        return (f"the witness was spawned with model: {run.spawn_model} and this run has no witness model pin; a "
                "witness runs as the plain Agent call spawns it (a pin is set once, at `init --witness-model`)")
    if pin is not None and run.spawn_model != pin:
        return (f"the witness was spawned with model: {run.spawn_model or '(none)'}; this run pins the witness model "
                f"to {pin}, so the Agent call carries `model: {pin}` exactly")
    off = sorted(k for k in (run.models_observed or {}) if pin is not None and not k.startswith(f"claude-{pin}-"))
    if off:
        return (f"the witness ran on {off} ({run.models_observed}); this run pins the witness model to {pin}, so "
                f"every record names a claude-{pin}- model")
    return None


def refusal_class(refused: Optional[str], model: Optional[str], read: Optional[str]) -> Optional[str]:
    """What a refusal was for (stored on the verdict, read by the Accountability Record; never parsed from wording)."""
    if not refused:
        return None
    return "model" if refused == model else "proof of read" if refused == read else "procedure"


def _reopen_for_reread(reg: Registry, run: WitnessRun) -> None:
    """Plan 0006 K (G7 E3): a worker job the recorder refused on procedure (nothing applied) may be read once more after
    the reader changed (`verdict ingest --agent <id> --reread`): its INGESTED manifest record goes back to OUTSTANDING
    for this read, and the new job supersedes the old one (`evidence_worker.ingest_job`). A verdict (a witness run) is
    never re-read: a refused witness recorded a FAIL on its items. A job already re-read is refused: one re-read per run."""
    prior = fs.run_by_agent(reg.flow, run.agent_id)
    if prior is None:
        raise Refused(f"agent {run.agent_id} has no recorded run; `verdict ingest --agent {run.agent_id}` without --reread")
    if prior.get("kind") != "job":
        raise Refused(f"agent {run.agent_id}'s run is verdict {prior.get('id')}; a witness verdict is never re-read")
    if not prior.get("refused"):
        raise Refused(f"job {prior['id']} applied its output; only a job refused on procedure is re-read")
    if prior.get("superseded_by"):
        raise Refused(f"job {prior['id']} was re-read already as {prior['superseded_by']}; a run is re-read once")
    rec = reg.flow["manifests"].get(str(prior.get("manifest")))
    if rec is None or rec.get("job") != prior["id"] or rec.get("status") != fs.INGESTED:
        raise Refused(f"job {prior['id']}'s manifest is not the INGESTED record of that job; nothing to re-read")
    rec["status"] = OUTSTANDING
    rec.pop("job", None)
    run.reread_of = prior["id"]


def _header(reg: Registry, run: WitnessRun, reread: bool = False) -> Tuple[dict, dict, Optional[str], dict, Optional[str]]:
    """(manifest record, manifest, the soft refusal that makes this run a recorded FAIL or None, the proof of read,
    the refusal's class)."""
    if reread:
        _reopen_for_reread(reg, run)
    elif fs.run_by_agent(reg.flow, run.agent_id) is not None:
        raise Refused(f"agent {run.agent_id}'s verdict is already ingested (a job refused on procedure may be re-read "
                      f"once: `verdict ingest --agent {run.agent_id} --reread`)")
    rec, m = manifest_for_prompt(reg, run.prompt)
    earlier = _earlier_sibling(reg, run, rec)
    if earlier:
        raise Refused(f"witness {earlier} stopped on manifest {m['sha'][:12]} before agent {run.agent_id} and is not "
                      f"ingested; the earliest witness is the manifest's verdict (`verdict ingest --agent {earlier}`)")
    proof = proof_of_read(run, m, rec.get("brief"))
    model, read = _model_problem(reg, run), read_problem(proof)
    if run.stop_class == tr.STOP_INFRA:      # only a mis-spawned INFRA_STOP reaches here (`ingest`): name the spawn
        refused = model or run.refused
    else:
        refused = run.refused or model or read or _binding_problem(m, run.verdict)
    return rec, m, refused, proof, refusal_class(refused, model, read)


# --------------------------------------------------------------------------- judging items


def _judge_in_scope(reg: Registry, corpus: Corpus, m: dict, run: WitnessRun, iid: str, scoped_hash: str,
                    entry: dict) -> dict:
    """One scoped item's outcome (pure: nothing is applied here). The outcome records the item's content hash and
    grade at judging time (plan 0003 D2): the key a later FAIL on the same content is compared with."""
    kind, item = reg.find_item(iid)
    out = {"hash": entry.get("hash"), "verdict": entry.get("verdict"), "reason": entry.get("reason"),
           "severity": entry.get("severity"), "note": entry.get("note")}
    if item is None:
        return dict(out, outcome=Outcome.STALE, problem="the item is no longer in the registry")
    if not _hash_binds(entry.get("hash"), scoped_hash):
        return dict(out, outcome=Outcome.STALE, problem=f"echoed hash {str(entry.get('hash'))[:16]!r} is neither the "
                                                        f"scoped hash nor its {fs.SHOWN_HASH_LEN}-char prefix")
    if item["hash"] != scoped_hash:
        return dict(out, outcome=Outcome.STALE, problem="the item changed since the manifest was built")
    out["hash"] = scoped_hash      # canonical: locks, the verdict anchor and _independent_passes compare it in full
    out["content_hash"], out["grade"] = reg.content_hash(kind, item), item.get("grade")
    if kind == "claim" and item.get("premises"):
        out["premises"] = list(item["premises"])     # the basis this verdict judged (the CONTESTED key excludes it)
    if entry.get("verdict") == "PASS":
        if iid in fs.failed(reg.flow) and m["role"] != Role.REMEDIATION:
            return dict(out, outcome=Outcome.IGNORED)
        if kind == "claim" and item.get("grade") == Grade.PENDING:      # A4 backstop: an ungraded claim never locks
            return dict(out, outcome=Outcome.UNGRADED, problem="the claim is graded PENDING; a PASS on no grade locks "
                                                               "nothing (grade it, then rebuild)")
        if iid.startswith("F") and item.get("load_bearing"):
            agents = _independent_passes(reg, iid, scoped_hash) | {run.agent_id}
            return dict(out, outcome=Outcome.LOCKED if len(agents) >= 2 else Outcome.PASS_RECORDED)
        return dict(out, outcome=Outcome.LOCKED)
    if entry.get("verdict") != "FAIL":
        return dict(out, outcome=Outcome.INVALID, problem="verdict must be PASS or FAIL")
    if entry.get("severity") is not None and entry.get("severity") not in fs.SEVERITIES:
        return dict(out, outcome=Outcome.INVALID, problem=f"severity must be one of {list(fs.SEVERITIES)}")
    problem = _fail_problem(corpus, entry)
    if problem:
        return dict(out, outcome=Outcome.INVALID, problem=problem)
    if is_locked(item):
        return dict(out, outcome=_dispute_outcome(item, entry), evidence=entry.get("evidence"))
    # D2: in a ROUND or EXIT scope, a FAIL on content a witness PASSed before at this grade is a contradiction to be
    # settled by a tiebreak, not a remediation. In a REMEDIATION or TIEBREAK scope a FAIL is final.
    prior = fl.prior_passes(reg, iid, (out["content_hash"], out["grade"])) if m["role"] in fs.CONTESTABLE_ROLES else []
    if prior:
        return dict(out, outcome=Outcome.CONTESTED, evidence=entry.get("evidence"), prior=prior)
    return dict(out, outcome=Outcome.FAILED, evidence=entry.get("evidence"))


def _dispute_outcome(item: dict, entry: dict) -> Outcome:
    """A FAIL on a locked, unchanged item whose entry already proved valid: a dispute only when its reason says the
    corpus contradicts the item (`fs.DISPUTE_REASONS`) and the user has not pinned the lock (keep-lock). Otherwise it
    is logged and the pass stands."""
    if (item.get("lock") or {}).get("pinned_by"):
        return Outcome.PINNED
    return Outcome.DISPUTE if Reason.parse(str(entry.get("reason")), "reason") in fs.DISPUTE_REASONS else Outcome.PINNED


def _judge_out_of_scope(reg: Registry, corpus: Corpus, iid: str, entry: dict, explicit: bool) -> dict:
    """An entry for an item outside the scope: a lock dispute when it FAILs a locked, unchanged item
    with valid evidence; otherwise logged."""
    _, item = reg.find_item(iid)
    out = {"hash": entry.get("hash"), "verdict": entry.get("verdict") or ("FAIL" if explicit else None),
           "reason": entry.get("reason"), "note": entry.get("note")}
    disputing = explicit or entry.get("verdict") == "FAIL"
    if item is None or not disputing or not is_locked(item) or not _hash_binds(entry.get("hash"), item["hash"]):
        return dict(out, outcome=Outcome.OUT_OF_SCOPE)
    out["hash"] = item["hash"]
    problem = _fail_problem(corpus, entry)
    if problem:
        return dict(out, outcome=Outcome.INVALID, problem=f"lock dispute: {problem}")
    return dict(out, outcome=_dispute_outcome(item, entry), evidence=entry.get("evidence"))


class Judgment(NamedTuple):
    """`judge`'s result: what the ingest applies and records."""
    rec: dict
    m: dict
    outcomes: Dict[str, dict]
    logged: List[dict]
    refused: Optional[str]
    proof: dict
    refusal_class: Optional[str]


Header = Tuple[dict, dict, Optional[str], dict, Optional[str]]


def judge(reg: Registry, corpus: Corpus, run: WitnessRun, header: Optional[Header] = None) -> Judgment:
    """Recompute every entry of a verdict without applying it: (manifest record, manifest, in-scope
    outcomes by id, out-of-scope log, the soft refusal). A refused run judges nothing: every scoped item is
    UNJUDGED. `header` is `_header`'s result when the caller already has it (ingest reads it once to route a worker
    manifest, plan 0006)."""
    rec, m, refused, proof, why = header if header is not None else _header(reg, run)
    w = run.verdict if not refused else {}
    scope = {iid: h for _, iid, h in fs.scope_items(m)}
    outcomes: Dict[str, dict] = {}
    logged: List[dict] = []
    seen: Set[str] = set()
    # The witness judged the corpus its manifest named; after a recheck or re-pin nothing it says locks.
    stale_corpus = m["corpus"].get("manifest_sha256") != reg.corpus_pin.get("manifest_sha256")
    entries = [(e, False) for e in w.get("items", [])] + [(e, True) for e in w.get("lock_disputes", [])]
    for entry, explicit in entries:
        iid = entry.get("id") if isinstance(entry, dict) else None
        what = "lock dispute" if explicit else "entry"
        if not isinstance(iid, str) or iid in seen:
            logged.append({"id": iid, "outcome": Outcome.INVALID, "problem": f"{what} without an id, or a repeated id"})
            continue
        seen.add(iid)
        if iid not in scope:
            logged.append(dict(_judge_out_of_scope(reg, corpus, iid, entry, explicit), id=iid))
        elif stale_corpus:
            outcomes[iid] = {"hash": entry.get("hash"), "outcome": Outcome.STALE,
                             "problem": "the manifest names a corpus pin that has since changed; rebuild"}
        else:      # a dispute on a scoped item is that item's FAIL (DISPUTE only if it is locked now)
            outcomes[iid] = _judge_in_scope(reg, corpus, m, run, iid, scope[iid],
                                            dict(entry, verdict="FAIL") if explicit else entry)
    for iid, h in scope.items():
        outcomes.setdefault(iid, {"hash": h, "outcome": Outcome.UNJUDGED})
    _hold_findings(reg, outcomes)
    return Judgment(rec, m, outcomes, logged, refused, proof, why)


def _hold_findings(reg: Registry, outcomes: Dict[str, dict]) -> None:
    """A finding's PASS locks only when everything it rests on (supports, againsts, their premises) is locked once
    this verdict applies (plan 0003 B3): a support FAILed, contested or unjudged in the same verdict, or an unlocked
    one outside it, holds the PASS as PASS-RECORDED and the finding stays unlocked until a witness judges it again."""
    for fid, o in list(outcomes.items()):
        if not fid.startswith("F") or o["outcome"] != Outcome.LOCKED:
            continue
        waiting = [iid for iid in uz.unlocked_at_use(reg, uz.finding_use(reg, fid))
                   if iid != fid and (outcomes.get(iid) or {}).get("outcome") != Outcome.LOCKED]
        if waiting:
            outcomes[fid] = dict(o, outcome=Outcome.PASS_RECORDED,
                                 problem=f"PASS held: {sorted(waiting, key=fs.id_order)} it rests on are not locked; the "
                                         "finding locks when a witness PASSes it with them locked")


# --------------------------------------------------------------------------- applying


def _escalate_dispute(reg: Registry, iid: str, o: dict, vid: str, run: WitnessRun, m: dict) -> dict:
    _, item = reg.find_item(iid)
    return es.raise_escalation(
        reg, EscalationKind.LOCK_DISPUTE, item=iid, hash=item["hash"],
        locked_by={k: (item.get("lock") or {}).get(k) for k in ("verdict", "manifest", "agent")},
        disputed_by={"verdict": vid, "agent": run.agent_id, "manifest": m["sha"]},
        reason=o.get("reason"), evidence=o.get("evidence"), note=o.get("note"))


def _apply_outcome(reg: Registry, iid: str, o: dict, vid: str, run: WitnessRun, m: dict) -> None:
    _, item = reg.find_item(iid)
    rem_failed = fs.failed(reg.flow)
    if o["outcome"] == Outcome.LOCKED:
        reg.set_lock(item, {"locked_hash": item["hash"], "manifest": m["sha"], "verdict": vid, "agent": run.agent_id,
                            "at": now()}, f"witness PASS ({vid})")
        rem_failed.pop(iid, None)
        reg.flow.get("contested", {}).pop(iid, None)
        reg.flow.get("reopened", {}).pop(iid, None)
    elif o["outcome"] == Outcome.FAILED:
        rem = reg.flow.get("remediation")
        if rem is None:
            rem = reg.flow["remediation"] = {"opened_at": now(), "phase": m.get("phase"), "verdicts": [],
                                             "failed": {}}
        if vid not in rem["verdicts"]:
            rem["verdicts"].append(vid)
        rem["failed"][iid] = {"verdict": vid, "hash": item["hash"], "reason": o.get("reason"),
                              "severity": o.get("severity")}
        reg.flow.get("contested", {}).pop(iid, None)
        reg.flow.get("reopened", {}).pop(iid, None)
        if m["role"] == Role.REMEDIATION:
            _check_item_stall(reg, iid, item, o, vid, m)
    elif o["outcome"] == Outcome.CONTESTED:
        # D2: no remediation opens; the item waits for one tiebreak witness (`manifest build --tiebreak`).
        reg.flow.setdefault("contested", {})[iid] = {
            "verdict": vid, "hash": item["hash"], "content_hash": o.get("content_hash"), "grade": o.get("grade"),
            "reason": o.get("reason"), "severity": o.get("severity"), "note": o.get("note"), "evidence": o.get("evidence"),
            "prior": list(o.get("prior") or []), "phase": m.get("phase"), "round": m.get("round"), "at": now()}
        reg.flow.get("reopened", {}).pop(iid, None)
    elif o["outcome"] == Outcome.DISPUTE:
        _escalate_dispute(reg, iid, o, vid, run, m)


def _check_item_stall(reg: Registry, iid: str, item: dict, o: dict, vid: str, m: dict) -> None:
    """ITEM_STALL counts REMEDIATION FAILs along the item's whole lineage (plan 0003 A8): a fix that is a new id
    continues the count instead of restarting it (G1: C60 -> C116 FAILed six remediation witnesses and never stalled)."""
    prior = stall.lineage_fails(reg, iid)         # this verdict is not ingested yet: its FAIL is the +1
    if len(prior) + 1 < fs.ITEM_STALL_AT:
        return
    fails = prior + [{"verdict": vid, "item": iid, "reason": o.get("reason")}]
    es.raise_escalation(reg, EscalationKind.ITEM_STALL, item=iid, hash=item["hash"],
                        verdicts=[f["verdict"] for f in fails], reasons=[f["reason"] for f in fails],
                        lineage=stall.lineage_chain(reg, iid), fails=fails, phase=m.get("phase"), round=m.get("round"))


def _plain(d: dict) -> dict:
    """An outcome with its enums as strings, ready for the registry."""
    return {k: (str(v) if isinstance(v, et.StrEnum) else v) for k, v in d.items()}


def _is_clean(outcomes: Dict[str, dict], logged: List[dict]) -> bool:
    """Every scoped item PASSed (locked, pass-recorded, or an earlier pass that stands) and no dispute stood."""
    return (all(o["outcome"] in (Outcome.LOCKED, Outcome.PASS_RECORDED, Outcome.PINNED) for o in outcomes.values())
            and not any(o["outcome"] == Outcome.DISPUTE for o in logged))


def _exit_territory(reg: Registry, corpus: Corpus, m: dict, run: WitnessRun, vid: str, refused: Optional[str]
                    ) -> Tuple[Dict[str, dict], List[dict], List[dict], bool]:
    """The territory half of an EXIT verdict: (thread outcomes, logged, locating proposals, clean). A witness
    whose manifest carried no territory stamp was asked to MAP (exit #1): the first map that locates a thread
    freezes version 1 and every later shard of that build merges into it, while a map that locates nothing is
    not clean and freezes nothing (a clean map still never closes the phase: `count_exit_build`); a witness
    whose manifest named a frozen version JUDGES it (never clean over an empty territory or while a thread is
    still to chase). A FAIL on a BOUNDARY thread escalates; any locating proposal means the territory has not
    converged (not clean)."""
    phase = m["phase"]
    w_t = run.verdict.get("territory") if not refused else None
    if m.get("territory") is None:                       # a mapping witness (exit #1, any shard of its build)
        if refused:
            return {}, [], [], False
        located, dropped = tt.map_exit(reg, corpus, phase, w_t, vid)
        logged = [{"thread": None, "outcome": "DROPPED", "problem": d["problem"]} for d in dropped]
        if not located:                                  # an empty map is no map (T-0002-d-Q1, user decision 2026-10-27)
            logged.append({"thread": None, "outcome": "INVALID", "problem": "the mapping witness located no territory "
                                                                            "thread; exit #1 must map the phase"})
        return {}, logged, [], located > 0
    if fs.territory(reg.flow, phase) is None:
        return {}, [{"thread": None, "outcome": "INVALID", "problem": "the manifest names a territory that no "
                                                                      "longer exists; rebuild"}], [], False
    outcomes, logged, proposals = tt.judge_threads(reg, corpus, phase, w_t, lambda e: _fail_problem(corpus, e),
                                                    m.get("closed_threads") or {})
    t = fs.territory(reg.flow, phase)
    tt.stamp_passes(reg, t, outcomes, m.get("thread_basis") or {})
    for label, o in outcomes.items():
        if o.get("outcome") == "FAIL" and o.get("dispute"):
            es.raise_escalation(reg, EscalationKind.BOUNDARY_DISPUTE, phase=phase, thread=label, version=t["version"],
                                disputed_by={"verdict": vid, "agent": run.agent_id, "manifest": m["sha"]},
                                reason=o.get("reason"), evidence=o.get("evidence"), note=o.get("note"))
    tt.record_proposals(reg, phase, proposals, vid)
    if not t["threads"]:                                 # defence in depth: a legacy empty freeze never closes
        logged.append({"thread": None, "outcome": "INVALID", "problem": f"territory v{t['version']} has no thread; "
                                                                        "propose the phase's threads"})
    # The witness judged the version its manifest stamped, with that version's backing (T-0002-f-11): a territory
    # changed since the build, a thread still to chase, or backing gone stale closes nothing (pyreview Phase G).
    moved = m["territory"] != fl.territory_stamp(reg, phase)
    chase, stale = fs.threads_to_chase(t), tt.stale_backing(reg, t)
    if moved:
        logged.append({"thread": None, "outcome": "INVALID", "problem": f"territory moved from v{m['territory'].get('version')} "
                                                                        f"to v{t['version']} since the build; rebuild"})
    # A PASS, carried ones included, holds for the backing and corpus the build showed (a manifest from before
    # `thread_basis` existed is not checked).
    bases = tt.thread_bases(reg, phase)
    edited = sorted(label for label, shown in (m.get("thread_basis") or {}).items() if bases.get(label) != shown)
    if edited:
        logged.append({"thread": None, "outcome": "INVALID", "problem": f"backing or corpus changed since the build under "
                                                                        f"thread(s) {edited}; a PASS closes nothing, rebuild"})
    if chase or stale:
        logged.append({"thread": None, "outcome": "INVALID", "problem": f"{len(chase)} thread(s) still to chase and "
                                                                        f"{len(stale)} with stale backing; a PASS closes nothing"})
    clean = bool(t["threads"]) and not (moved or edited or chase or stale) \
        and all(o["outcome"] in ("PASS", "PINNED") for o in outcomes.values()) and not proposals
    # Plan 0006 K (G7 pause 5, K-8): a FAIL on a COVERED thread reopens it with the failed backing kept, after this
    # verdict's own cleanliness is read on the version it judged (a FAIL is never clean, so nothing here changes `clean`)
    reopened = tt.fail_backing(reg, phase, outcomes, vid)
    if reopened:
        logged.append({"thread": None, "outcome": "REOPENED", "problem": f"{len(reopened)} thread(s) reopened: the "
                                                                         f"backing this witness FAILed is kept as failed_backing; COVER re-backs them"})
    return outcomes, logged, proposals, clean


def _critic(reg: Registry, corpus: Corpus, run: WitnessRun, vid: str, refused: Optional[str]) -> Tuple[str, dict]:
    """The CRITIC verdict: CLEAN with no locating vein certifies completeness (PASS); anything else records the
    veins that locate and leaves the deliverable blocked."""
    if refused:
        return "FAIL", {"veins": [], "dropped": []}
    w = run.verdict
    veins, dropped = [], []
    for raw in w.get("veins") or []:
        n, problem = relocate_segments(corpus, (raw or {}).get("substance") if isinstance(raw, dict) else None)
        if problem or n == 0:
            dropped.append({"vein": raw, "problem": problem or "a vein needs a locating substance span"})
        else:
            veins.append({"label": tt.thread_label(raw.get("label")) or "unlabeled", "substance": raw["substance"],
                          "axis": raw.get("axis"), "note": raw.get("note")})
    claimed = str(w.get("result") or "").upper()
    result = "PASS" if claimed == "CLEAN" and not veins else "FAIL"
    if result == "PASS":
        # Bound to the registry it judged: fs.certificate_stands compares items_sha and the phases' state.
        reg.flow["completeness_certified"] = {"verdict": vid, "at": now(), "parts": w.get("parts"),
                                              "items_sha": reg.items_sha(), "head": reg.data.get("head")}
    else:
        reg.flow["completeness_certified"] = None
        # Plan 0006 K (K-9): a vein is a coverage gap with a locating span, which is exactly a territory thread. Each
        # vein is recorded as a locating proposal on the phase it names (else the central phase, else the last mapped
        # phase); `flow next` then prints `phase reopen` and `territory propose --from-verdict`, and the thread goes
        # through COVER, the chase and the judging exit like any other. Before this, a vein was stored and nothing read
        # it: row 21 rebuilt the CRITIC on unchanged state (G7 wrong-line #10).
        mapped = sorted(reg.flow.get("territory") or {})
        for vein in veins:
            raw_phase = next((str(r.get("phase")) for r in (w.get("veins") or []) if isinstance(r, dict)
                              and tt.thread_label(r.get("label")) == vein["label"]), None)
            phase = raw_phase if raw_phase in mapped else (fs.CENTRAL_PHASE if fs.CENTRAL_PHASE in mapped
                                                           else (mapped[-1] if mapped else None))
            vein["phase"] = phase
            if phase is not None:
                tt.record_proposals(reg, phase, [{"label": vein["label"], "substance": vein["substance"],
                                                  "status": str(fs.ThreadStatus.OPEN), "vein": True,
                                                  "axis": vein.get("axis"), "note": vein.get("note")}], vid)
        reg.flow.setdefault("veins", {})[vid] = veins
    return result, {"claimed": claimed or None, "veins": veins, "dropped": dropped, "parts": w.get("parts")}


def void_manifest(reg: Registry, prefix: str, reason: str) -> dict:
    """`manifest void` with its exit consequence (tracker 0015 a-1; pyreview B Correctness): an EXIT shard voided after a
    sibling's verdict completes its build, so the build's exit count moves here, under the same lock, and the move is
    bound into the chain by its own flow event (a flow mutation with no event fails the save). `evidence_flow` cannot
    import this module, so the CLI calls this instead of `fl.void_manifest`."""
    rec = fl.void_manifest(reg, prefix, reason)
    m = rec["manifest"]
    if m.get("role") == Role.EXIT:
        settled = count_exit_build(reg, m)
        if settled is not None:
            reg.flow_event("exit-build-settled", manifest=m["sha"], build=m.get("build"), phase=m.get("phase"),
                           verdicts=settled, by="void")
    return rec


def count_exit_build(reg: Registry, m: dict) -> Optional[List[str]]:
    """One exit attempt = one build (all its shards). Once every shard of this build is ingested the
    phase's consecutive exit-FAIL count moves once: +1 if any shard that judged failed (EXIT_STALL at the ceiling),
    reset to 0 if every shard judged and passed; a build with a shard refused on procedure (its first refusal in a row,
    `free_refusal`) and no judged FAIL leaves the streak and the phase as they are (plan 0004 A4, d-6). An all-PASS
    judging build CLOSES the phase by exit; an all-PASS mapping build (exit #1, no territory stamp) only records the map
    and leaves the phase open (T-0002-f-11). A failed mapping build still counts: the exit-FAIL ceiling is the loop's
    cost ceiling, and a repeated refusal is a FAIL like any other. A build with a VOIDed shard never passes (pyreview B
    Security-Ops THREAT-1: voiding the hard shard and passing the easy one would close the phase with backing no
    witness judged; a wrong scope voids the build, rebuild it), and a build every shard of which was VOIDed judged
    nothing and moves nothing (pyreview B Correctness: an empty build must never read as all-PASS). Returns the
    build's ingested verdict ids once settled, None while a shard is outstanding."""
    verdicts, voided = _exit_build_verdicts(reg, m)
    if verdicts is None:
        return None
    judged = [reg.flow["verdicts"][vid] for vid in verdicts if not _free_refusal(reg.flow["verdicts"][vid])]
    if any(v["result"] == "FAIL" for v in judged):
        _on_exit_fail(reg, m["phase"])
    elif judged and not voided and len(judged) == len(verdicts):
        _on_exit_pass(reg, m, verdicts)
    return verdicts


def _exit_build_verdicts(reg: Registry, m: dict) -> Tuple[Optional[List[str]], bool]:
    """(the verdict ids of the ingested shards of m's build, whether any shard of it is VOID); the ids are None while a
    shard is still OUTSTANDING (a VOIDed shard judged nothing and holds the count up no longer: pyreview Phase A
    Correctness; it does keep the build from passing: pyreview B Security-Ops)."""
    recs = [rec for rec in reg.flow["manifests"].values() if rec["manifest"].get("build") == m.get("build")]
    voided = any(rec["status"] == fs.VOID for rec in recs)
    if any(rec["status"] == OUTSTANDING for rec in recs):
        return None, voided
    return [rec["verdict"] for rec in recs if rec["status"] == INGESTED], voided


def _on_exit_pass(reg: Registry, m: dict, verdicts: List[str]) -> None:
    """Every shard judged and passed: the streak resets; a mapping build records the map, a judging build closes."""
    phase = m["phase"]
    reg.flow.setdefault("exit_fails", {})[phase] = 0
    if m.get("territory") is None:
        es.record_map(reg, phase, m.get("build"), verdicts)
    else:
        es.close_by_exit(reg, phase, m.get("build"), verdicts)


def _on_exit_fail(reg: Registry, phase: str) -> None:
    """A judged FAIL: the streak moves once; EXIT_STALL at the ceiling unless one is already open."""
    fails = reg.flow.setdefault("exit_fails", {})
    fails[phase] = int(fails.get(phase, 0)) + 1
    stalled = any(e["kind"] == EscalationKind.EXIT_STALL and e.get("phase") == phase for e in reg.open_escalations())
    if fails[phase] >= fs.EXIT_STALL_AT and not stalled:
        es.raise_escalation(reg, EscalationKind.EXIT_STALL, phase=phase, exit_fails=fails[phase],
                            builds=_exit_builds(reg, phase))


def _free_refusal(v: dict) -> bool:
    """A verdict refused on procedure that costs nothing (plan 0004 A4, d-6): the first refusal in a row on its scope."""
    return bool(v.get("refused")) and bool(v.get("free_refusal"))


def _repeat_refusal(reg: Registry, m: dict) -> bool:
    """Whether the most recent **earlier build** on this manifest's scope (same role, phase and round) had a shard
    refused on procedure (pyreview A Security-Ops / Correctness): a second refusal in a row costs a cycle and an exit
    FAIL again, so stopping a witness that looks headed for a FAIL and respawning it is no free verdict shopping. The
    shards of one build are one attempt (user decision, 2026-11-05, tracker 0015 a-2: "One attempt per build"): a sibling
    shard refused on the same systemic cause is not the repeat, the next build's refusal is; and any refused shard of
    the previous build counts, not only its last-ingested one (pyreview B Security-Ops THREAT-3: a sibling PASS ingested
    after the refusal must not wipe the streak)."""
    def build_of(v: dict) -> object:
        return reg.flow["manifests"][v["manifest"]]["manifest"].get("build")
    earlier = [v for _, v in fs.verdicts_in_order(reg.flow)
               if (v.get("role"), v.get("phase"), v.get("round")) == (m["role"], m.get("phase"), m.get("round"))
               and build_of(v) != m.get("build")]
    if not earlier:
        return False
    previous = build_of(earlier[-1])
    return any(v.get("refused") for v in earlier if build_of(v) == previous)


def _exit_builds(reg: Registry, phase: str) -> List[str]:
    """The build ids of every exit attempt of a phase, in verdict order."""
    builds: List[str] = []
    for v in reg.flow["verdicts"].values():
        if v.get("role") != Role.EXIT or v.get("phase") != phase:
            continue
        build = reg.flow["manifests"][v["manifest"]]["manifest"].get("build")
        if build not in builds:
            builds.append(build)
    return builds


def ingest(reg: Registry, corpus: Corpus, run: WitnessRun, reread: bool = False) -> dict:
    """Ingest one stopped witness. PASS locks the scoped hash; FAIL with re-locating evidence sets the item
    FAILED and opens (or extends) the remediation; FAIL on a locked, unchanged item raises LOCK_DISPUTE and
    leaves the item exactly as it was; a stale hash (or a manifest built on an earlier corpus pin) changes
    nothing about the item; out-of-scope entries are logged and block only when they are a valid lock
    dispute; a refused run (stopped early, no proof of read, a spawn off the witness model pin, prose, payload
    mismatch) is a FAIL that judges nothing.
    The result is computed, never read. Plan 0004 A4: a witness the infrastructure killed (INFRA_STOP) is recorded as a
    death and its manifest stays OUTSTANDING for a retry with the same prompt (`_ingest_death`; a second death on one
    manifest raises a STEER); a procedural refusal is recorded REFUSED, and the first one in a row on its scope costs its
    round no cycle and its phase no exit FAIL (`free_refusal`; a repeat costs both); a BUDGET_ALARM is checked last."""
    reg.check_corpus(corpus)
    if run.stop_class == tr.STOP_INFRA and _model_problem(reg, run) is None:   # a mis-spawned witness is no retry
        return _ingest_death(reg, run)
    deaths = _note_sibling_deaths(reg, run)
    header = _header(reg, run, reread)
    if header[1]["role"] in fs.WORKER_ROLES:
        # Plan 0006 R1: a worker is a witness in transport; proven on its manifest exactly as above, its output is DATA
        # the recorder applies (a job `J<n>`), never a verdict. Nothing below (outcomes, locks, remediation, cycles,
        # exit streaks, the verdict anchor) applies to it.
        return wk.ingest_job(reg, corpus, run, *header, deaths)
    j = judge(reg, corpus, run, header)
    rec, m, outcomes, logged, refused = j.rec, j.m, j.outcomes, j.logged, j.refused
    free = bool(refused) and not _repeat_refusal(reg, m)          # read before this verdict is recorded
    vid = fs.next_id(reg.flow, "V")
    for iid, o in sorted(outcomes.items(), key=lambda kv: fs.id_order(kv[0])):
        _apply_outcome(reg, iid, o, vid, run, m)
    for o in logged:
        if o["outcome"] == Outcome.DISPUTE:
            _escalate_dispute(reg, o["id"], o, vid, run, m)
    # A retired FAIL-set item whose successors are now locked settles (A5); an emptied remediation closes (every LOCKED
    # outcome popped its entry).
    settled = fl.settle_retired(reg)
    fs.drop_failed(reg.flow, [])
    clean = _is_clean(outcomes, logged) and refused is None
    threads: Dict[str, dict] = {}
    proposals: List[dict] = []
    critic: Optional[dict] = None
    if m["role"] == Role.EXIT:
        threads, t_logged, proposals, t_clean = _exit_territory(reg, corpus, m, run, vid, refused)
        logged += t_logged
        clean = clean and t_clean
    elif m["role"] == Role.CRITIC:
        result_c, critic = _critic(reg, corpus, run, vid, refused)
        clean = clean and result_c == "PASS"
    result = "PASS" if clean else "FAIL"
    rec["status"], rec["verdict"] = INGESTED, vid
    w = run.verdict
    usage = dict(run.usage or {})
    subagent_tokens = usage.pop("subagent_tokens", None)          # one owner: the top-level field `report` sums
    reg.flow["verdicts"][vid] = {
        "id": vid, "agent": run.agent_id, "session": run.session, "manifest": m["sha"], "role": m["role"],
        "phase": m.get("phase"), "round": m.get("round"), "at": now(), "started": run.started,
        "transcript_sha256": run.transcript_sha256, "prompt_sha256": run.prompt_sha256, "result": result,
        "refused": refused, "registry_head": m.get("registry_head"),
        "proof_of_read": j.proof, "refused_class": j.refusal_class, "model_observed": run.model_observed,
        "models_observed": run.models_observed, "spawn_model": run.spawn_model,
        "outcomes": {k: _plain(v) for k, v in outcomes.items()}, "logged": [_plain(o) for o in logged],
        "threads": threads, "proposals": [p["label"] for p in proposals], "critic": critic,
        "rules": w.get("rules"), "territory": w.get("territory"), "out_of_scope": w.get("out_of_scope"),
        "settled": settled, "cycle": m.get("cycle") or 0,
        # Plan 0003 C5: what the witness cost, from its own transcript (evidence_transcript.usage); `subagent_tokens`
        # is the figure Claude Code reports and `report` sums, `usage` the deduplicated API sums behind it.
        "usage": usage, "subagent_tokens": subagent_tokens,
        "stop_class": tr.STOP_PROCEDURAL if refused else tr.STOP_VERDICT, "siblings_died": deaths,
        "free_refusal": free,
    }
    ws.record_verdict_anchor(reg.data["notebook"], reg.flow["verdicts"][vid])     # before the save (T-0002-c-1)
    if m["role"] == Role.EXIT:
        count_exit_build(reg, m)
    if free:
        fl.give_back_cycle(reg, m, "refused")     # d-6: a build no shard of which judged anything is no cycle
    elif result == "FAIL":
        _count_round_cycle(reg, m, outcomes)
    _check_alarm(reg)
    reg.flow_event("verdict-ingest", verdict=vid, agent=run.agent_id, manifest=m["sha"], result=result,
                   refused=refused, remediation_open=reg.flow.get("remediation") is not None)
    return reg.flow["verdicts"][vid]


def _ingest_death(reg: Registry, run: WitnessRun) -> dict:
    """An INFRA_STOP (plan 0004 A4, d-9): the run is proven a witness on an OUTSTANDING manifest (the exact render) and
    the infrastructure killed it, so it is no verdict. Recorded as a death on the manifest record and a `witness-died`
    flow event; the manifest stays OUTSTANDING (same scope, same nonce), and a retry spawned with the same prompt is
    ingested normally. Returns a death record (no verdict id), which the recorder and the CLI print."""
    if fs.run_by_agent(reg.flow, run.agent_id) is not None:
        raise Refused(f"agent {run.agent_id}'s verdict is already ingested")
    rec, m = manifest_for_prompt(reg, run.prompt)
    if run.agent_id in fs.died_agents(rec):
        raise Refused(f"agent {run.agent_id} is already recorded as died on manifest {m['sha'][:12]}")
    entry = _record_run_death(rec, m, run, "own stop")
    infra = [d for d in fs.died(rec) if fs.death_cause(d) == fs.DEATH_INFRA]
    if len(infra) >= 2:
        # pyreview A Security-Ops: the actor can cause a real API error (a network drop, a sleep) once it sees a FAIL
        # coming. One death is a retry; a second on the same manifest is shown to the user before the next.
        es.raise_steer(reg, f"a retry on manifest {m['sha'][:12]}",
                       f"{len(infra)} witnesses on manifest {m['sha'][:12]} died on infrastructure errors "
                       f"({'; '.join(d['error'][:80] for d in infra[-2:])}); spawning another needs the user's go-ahead "
                       "(`continue`)", None, m.get("phase"), by="tool")
    _check_alarm(reg)
    reg.flow_event("witness-died", manifest=m["sha"], agent=run.agent_id, error=entry["error"])
    return {"id": None, "stop_class": tr.STOP_INFRA, "agent": run.agent_id, "manifest": m["sha"], "role": m["role"],
            "phase": m.get("phase"), "error": entry["error"], "died": len(rec["died"]), "outcomes": {}, "logged": [],
            "result": None, "subagent_tokens": entry["subagent_tokens"]}


def _check_alarm(reg: Registry) -> Optional[dict]:
    """Raise the BUDGET_ALARM `evidence_alarm.check` computes, if any (plan 0004 A6)."""
    detail = alarm.check(reg)
    return es.raise_escalation(reg, EscalationKind.BUDGET_ALARM, **detail) if detail else None


def _count_round_cycle(reg: Registry, m: dict, outcomes: Dict[str, dict]) -> None:
    """ROUND_STALL (plan 0003 A9): a FAIL verdict that judged an item against (FAILED, CONTESTED, DISPUTE or INVALID)
    on a build that was the round's ROUND_STALL_AT-th in-round cycle (or later) raises the round-level escalation
    with its cycle record, once per build, mirroring EXIT_STALL. A PASS ends the loop by itself and raises nothing."""
    detail = stall.round_stall_detail(reg, m, outcomes)
    if detail is not None:
        es.raise_escalation(reg, EscalationKind.ROUND_STALL, **detail)
