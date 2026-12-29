#!/usr/bin/env python3
"""witness_state.py -- the witness-state file helpers, shared by the CLI and the hook-side library (plan 0002
Phase E, T-0002-d-R6).

`witness.py` is a CLI module (argparse, `main`); `evidence_gate` (imported by the SubagentStop recorder) and
the Phase E PreToolUse hooks need its state helpers without importing a CLI. This module holds them and
depends only on `evidence_io`; `witness.py` re-exports the state-file helpers its callers used before the split
(NOTEBOOK_RE, load_state, save_state, schema2, state_dir, state_lock, state_path, update_gate, valid_notebook).
It also holds the two anchors outside the project tree: the registry head (T-0002-b-8) and the verdict/carry
anchor (T-0002-c-1), with `integrity_problems` the one check the CLI preflight and the hooks share.

State file: observability/witness-state/<notebook_id>.json (or WITNESS_STATE_DIR). Writers hold
`state_lock`; hooks read lock-free.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
from pathlib import Path
from typing import ContextManager, Dict, List, Optional, Tuple

from evidence_io import LOCK_TIMEOUT, REGISTRY_NAME, Refused, atomic_write_json, evidence_dir, locked, now, project_root

NOTEBOOK_RE = re.compile(r"[0-9a-fA-F-]{8,64}")   # a NotebookLM id; the state filename is built from it
ANCHOR_ENV = "RA2_ANCHOR_DIR"


def state_dir() -> Path:
    """observability/witness-state (or WITNESS_STATE_DIR), read at call time like evidence_io's paths."""
    return Path(os.environ.get("WITNESS_STATE_DIR", str(project_root() / "observability" / "witness-state")))


def valid_notebook(notebook_id: object) -> bool:
    return isinstance(notebook_id, str) and bool(NOTEBOOK_RE.fullmatch(notebook_id))


def state_path(notebook_id: str) -> Path:
    if not valid_notebook(notebook_id):
        raise Refused(f"--notebook {notebook_id!r} is not a NotebookLM id")
    return state_dir() / f"{notebook_id}.json"


def load_state(notebook_id: str, strict: bool = False) -> Optional[dict]:
    """The state file, None when absent. An unreadable or malformed file also reads as None for the hooks
    (they fail open on no state by design) but is a refusal for every writer (`strict`), so a corrupt file
    is never silently replaced."""
    p = state_path(notebook_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        if strict:
            raise Refused(f"witness state {p} is unreadable ({exc}); repair or move it by hand") from exc
        return None
    if not isinstance(data, dict):
        if strict:
            raise Refused(f"witness state {p} is not an object")
        return None
    return data


def state_lock(notebook_id: str, timeout: float = LOCK_TIMEOUT) -> "ContextManager[None]":
    """The lock every read-modify-write of one notebook's state holds (writers only; hooks read lock-free)."""
    path = state_path(notebook_id)
    return locked(path.parent / f".{notebook_id}.state.lock", timeout)


def save_state(state: dict) -> None:
    atomic_write_json(state_path(state["notebook_id"]), state)


def bump_asks(notebook_id: str, n: int, timeout: float = 1.0) -> None:
    """Advance a schema-1 notebook's witness cadence counter by `n` (witness-gate, after an allowed ask). The lock
    wait stays well under the hook's 5 s timeout: a held lock refuses (the hook reports it) instead of the hook
    being killed with the bump lost silently."""
    with state_lock(notebook_id, timeout):
        state = load_state(notebook_id, strict=True)
        if state:
            state["asks_since_witness"] = int(state.get("asks_since_witness") or 0) + n
            save_state(state)


def update_gate(notebook_id: str, gate: dict) -> Path:
    """Write the schema-2 `gate` projection (evidence_flow.gate_block) under the state lock, keeping the
    observer fields (methodology_loaded, checkpoints, verdicts, gotcha counters). The legacy fields the
    hooks still read (`last_verdict`, `completeness_certified`) are overwritten from the gate, so a value
    typed into the state file does not survive the next projection. A projection older than the one on
    disk (fewer registry events) is refused; an unreadable state file is refused, never replaced."""
    path = state_path(notebook_id)
    with state_lock(notebook_id):
        state = load_state(notebook_id, strict=True) or {"notebook_id": notebook_id, "created_at": now()}
        have = (state.get("gate") or {}).get("registry_events")
        if isinstance(have, int) and have > int(gate.get("registry_events") or 0):
            raise Refused(f"gate on disk is newer ({have} registry events) than this projection "
                          f"({gate.get('registry_events')}); nothing written")
        last = gate.get("last_verdict")
        state.update({"notebook_id": notebook_id, "schema": 2, "gate": gate, "updated_at": now(),
                      "completeness_certified": bool(gate.get("completeness_certified")),
                      "last_verdict": ({"phase": last.get("phase"), "result": last["result"], "at": last.get("at"),
                                        "severity": "none" if last["result"] == "PASS" else "major",
                                        "deviations": "", "registry_verdict": last["id"]} if last else None)})
        save_state(state)
    return path


def anchor_dir() -> Path:
    """Where registry heads are anchored (T-0002-b-8): outside the project tree, under the hooks' state
    (`~/.claude/hooks/state/ra2-anchors`; home from the password database, so a changed $HOME does not move
    it). RA2_ANCHOR_DIR redirects it for tests; the Phase E gate denies the name in a schema-2 session."""
    override = os.environ.get(ANCHOR_ENV)
    if override:
        return Path(override)
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "hooks" / "state" / "ra2-anchors"


def anchor_path(notebook_id: str) -> Path:
    if not valid_notebook(notebook_id):
        raise Refused(f"{notebook_id!r} is not a NotebookLM id")
    return anchor_dir() / f"{notebook_id}.json"


def read_anchor(notebook_id: str) -> Optional[dict]:
    """The anchored head, None when the notebook was never anchored. An unreadable anchor is a refusal: it is
    never treated as absent (that would let a deleted-then-garbled anchor reset the rollback check)."""
    p = anchor_path(notebook_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise Refused(f"registry anchor {p} is unreadable ({exc}); the user decides how to restore it") from exc
    if not isinstance(data, dict):
        raise Refused(f"registry anchor {p} is not an object; the user decides how to restore it")
    return data


def anchor_problem(anchor: Optional[dict], events: List[dict]) -> Optional[str]:
    """Why a registry (its event list) does not extend its anchor, or None. The registry may be ahead of the
    anchor (a transition saved and its projection failed); it may never be behind it or disagree with it."""
    if anchor is None:
        return None
    n, head = anchor.get("events"), anchor.get("head")
    if type(n) is not int or n < 0 or (n > 0 and not isinstance(head, str)):   # bool is an int: refuse it
        return "the registry anchor is malformed"
    if n == 0:
        return None
    if len(events) < n:
        return (f"the registry holds {len(events)} events but its anchor recorded {n} (head {head[:12]}): the "
                "registry was rolled back")
    got = events[n - 1].get("sha") if isinstance(events[n - 1], dict) else None
    if got != head:
        return (f"event {n} of the registry is {str(got)[:12]}, not the anchored head {head[:12]}: the event chain "
                "was rewritten")
    return None


def write_anchor(notebook_id: str, head: Optional[str], events: List[dict], items_sha: str) -> None:
    """Anchor the registry head after a saved transition; never backwards (a registry that does not extend
    the current anchor is refused, not re-anchored)."""
    with locked(anchor_dir() / f".{notebook_id}.anchor.lock"):
        why = anchor_problem(read_anchor(notebook_id), events)
        if why:
            raise Refused(f"{why}; the anchor is not moved. Nothing in the flow proceeds until the user decides")
        atomic_write_json(anchor_path(notebook_id), {"notebook": notebook_id, "head": head, "events": len(events),
                                                     "items_sha": items_sha, "at": now()})


def verdict_anchor_path(notebook_id: str) -> Path:
    return anchor_path(notebook_id).with_suffix(".verdicts.jsonl")


def verdict_anchor_entry(v: dict) -> dict:
    """The part of an ingested verdict that never changes afterwards: who judged which manifest, the result,
    and every item it LOCKED with the hash it locked. A verdict ingested under plan 0005 (it carries `proof_of_read`)
    also anchors what the Accountability Record prints about it: the refusal and its class, the spawn and observed
    model, and a digest of the proof of read (pyreview Phase A Security-Ops: hand-editing them, or deleting the proof
    to make the record print as before plan 0005, is caught). An older verdict's entry is unchanged, so its anchor
    line still compares equal; cost fields stay outside (they only feed alarms that prompt)."""
    entry = {"verdict": v.get("id"), "manifest": v.get("manifest"), "agent": v.get("agent"), "role": v.get("role"),
             "result": v.get("result"),
             "locked": {iid: o.get("hash") for iid, o in sorted((v.get("outcomes") or {}).items())
                        if isinstance(o, dict) and o.get("outcome") == "LOCKED"}}
    if "proof_of_read" in v:
        proof = json.dumps(v["proof_of_read"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        entry.update(refused=v.get("refused"), refused_class=v.get("refused_class"), spawn_model=v.get("spawn_model"),
                     model_observed=v.get("model_observed"), proof_of_read=hashlib.sha256(proof).hexdigest()[:16])
    return entry


def job_anchor_entry(j: dict) -> dict:
    """The part of an ingested worker job that never changes afterwards (plan 0006 C, tracker 0018 a-13): who ran
    which manifest in which role, the result, the refusal and its class, the spawn and observed model, and digests of
    what the recorder applied, what it rejected and the proof of read. `report` counts worker-vs-actor judgments
    from the jobs, so a job appended by hand with `by="worker J<n>"` events (chain-valid) is caught at the next
    transition as a verdict written by hand is. Cost fields stay outside (they only feed alarms that prompt)."""
    def digest(value: object) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    return {"job": j.get("id"), "manifest": j.get("manifest"), "agent": j.get("agent"), "role": j.get("role"),
            "result": j.get("result"), "refused": j.get("refused"), "refused_class": j.get("refused_class"),
            "spawn_model": j.get("spawn_model"), "model_observed": j.get("model_observed"),
            "applied": digest(j.get("applied") or {}), "rejected": digest(j.get("rejected") or []),
            "proof_of_read": digest(j.get("proof_of_read") or {})}


def _append_anchor_line(notebook_id: str, entry: dict) -> None:
    """One fsynced line on the verdict anchor. os.open, not open(): the file mode is explicit (0o644)
    whatever the umask."""
    line = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    with locked(anchor_dir() / f".{notebook_id}.anchor.lock"):
        fd = os.open(str(verdict_anchor_path(notebook_id)), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def record_verdict_anchor(notebook_id: str, v: dict) -> None:
    """Append an ingested verdict to the notebook's verdict anchor (T-0002-c-1), BEFORE the registry is saved:
    a verdict the registry holds was anchored by its ingest, whatever happens to the save or the projection.
    Append-only; a later line for the same id (a save that failed and an id reused) supersedes."""
    _append_anchor_line(notebook_id, verdict_anchor_entry(v))


def record_carry_anchor(notebook_id: str, iid: str, verdict: Optional[str], old: Optional[str], new: str) -> None:
    """Append a corpus-recheck carry (a locked item's hash moved from `old` to `new` with its lock kept),
    before the registry is saved: a carried lock is valid only along anchored carries from the hash its
    verdict LOCKED."""
    _append_anchor_line(notebook_id, {"carry": iid, "verdict": verdict, "from": old, "to": new})


def record_job_anchor(notebook_id: str, j: dict) -> None:
    """Append an ingested worker job to the notebook's verdict anchor (plan 0006 C, a-13), BEFORE the registry is
    saved, as `record_verdict_anchor` does for a verdict. A later line for the same id supersedes."""
    _append_anchor_line(notebook_id, job_anchor_entry(j))


def read_anchor_entries(notebook_id: str) -> Tuple[Dict[str, dict], Dict[str, List[Tuple[str, str]]], Dict[str, dict]]:
    """({verdict id: entry}, {item id: [(from, to) carries]}, {job id: entry}); an unreadable or malformed anchor is a
    refusal, never 'nothing anchored'. The `job` entry kind (plan 0006 C) is read here before any writer emits one:
    a reader that did not know it would refuse the whole anchor (tracker 0018 a-13)."""
    path = verdict_anchor_path(notebook_id)
    verdicts: Dict[str, dict] = {}
    carries: Dict[str, List[Tuple[str, str]]] = {}
    jobs: Dict[str, dict] = {}
    if not path.is_file():
        return verdicts, carries, jobs
    try:
        for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            entry = json.loads(raw)
            if isinstance(entry, dict) and isinstance(entry.get("carry"), str):
                carries.setdefault(entry["carry"], []).append((str(entry.get("from")), str(entry.get("to"))))
            elif isinstance(entry, dict) and isinstance(entry.get("verdict"), str):
                verdicts[entry["verdict"]] = entry
            elif isinstance(entry, dict) and isinstance(entry.get("job"), str):
                jobs[entry["job"]] = entry
            else:
                raise ValueError(f"line {n} is not a verdict, carry or job entry")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise Refused(f"verdict anchor {path} is unreadable ({exc}); the user decides how to restore it") from exc
    return verdicts, carries, jobs


def read_verdict_anchor(notebook_id: str) -> Tuple[Dict[str, dict], Dict[str, List[Tuple[str, str]]]]:
    """({verdict id: entry}, {item id: [(from, to) carries]}): `read_anchor_entries` without the jobs."""
    verdicts, carries, _ = read_anchor_entries(notebook_id)
    return verdicts, carries


def anchored_verdicts(notebook_id: str) -> Dict[str, dict]:
    return read_verdict_anchor(notebook_id)[0]


def anchored_jobs(notebook_id: str) -> Dict[str, dict]:
    return read_anchor_entries(notebook_id)[2]


def _reachable(start: Optional[str], carries: List[Tuple[str, str]]) -> set:
    """Every hash an anchored LOCKED hash reaches through anchored carries."""
    seen = {start} if start else set()
    grew = True
    while grew:
        grew = False
        for old, new in carries:
            if old in seen and new not in seen:
                seen.add(new)
                grew = True
    return seen


def verdict_problems(data: dict, anchored: Dict[str, dict],
                     carries: Optional[Dict[str, List[Tuple[str, str]]]] = None,
                     jobs: Optional[Dict[str, dict]] = None) -> List[str]:
    """Why the registry's verdicts, jobs and locks are not the ones ingests anchored (T-0002-c-1: a lock event
    appended with a recomputed chain, or a verdict record written by hand, passes every in-file check). A
    carried lock must reach its hash from the LOCKED hash through anchored carries. A worker job (plan 0006 C,
    a-13) is held to its anchor the same way; `jobs` None means no job was anchored."""
    carries = carries or {}
    jobs = jobs or {}
    problems = []
    for vid, v in sorted(((data.get("flow") or {}).get("verdicts") or {}).items()):
        a = anchored.get(vid)
        if a is None:
            problems.append(f"verdict {vid} was never anchored by an ingest")
        elif verdict_anchor_entry(v) != a:
            problems.append(f"verdict {vid} is not the verdict its ingest anchored")
    for jid, j in sorted(((data.get("flow") or {}).get("jobs") or {}).items()):
        a = jobs.get(jid)
        if a is None:
            problems.append(f"job {jid} was never anchored by an ingest")
        elif job_anchor_entry(j) != a:
            problems.append(f"job {jid} is not the job its ingest anchored")
    for key in ("claims", "findings", "leads", "asks"):
        for iid, item in sorted((data.get(key) or {}).items()):
            lock = item.get("lock") if isinstance(item, dict) else None
            if not lock:
                continue
            a = anchored.get(lock.get("verdict")) if isinstance(lock, dict) else None
            if a is None or iid not in a.get("locked", {}):
                who = lock.get("verdict") if isinstance(lock, dict) else repr(lock)
                problems.append(f"{iid} is locked by {who}, but no anchored ingest LOCKED it")
            elif lock.get("locked_hash") not in _reachable(a["locked"][iid], carries.get(iid, [])):
                problems.append(f"{iid}'s lock hash is not the hash verdict {lock.get('verdict')} LOCKED (nor an "
                                "anchored corpus-recheck carry of it)")
    return problems


def integrity_problems(notebook_id: str, data: dict) -> Tuple[Optional[str], List[str]]:
    """(the head-anchor problem, the verdict/lock problems) of a registry's data: the one check the CLI's
    preflight and the hooks share. A missing head anchor is a problem once the notebook has a verdict anchor
    or a projected gate that saw more events than the registry holds (the anchor file was removed to hide a
    rollback)."""
    events = data.get("events") or []
    anchor = read_anchor(notebook_id)
    head = anchor_problem(anchor, events)
    if anchor is None and head is None:
        gate_events = ((load_state(notebook_id) or {}).get("gate") or {}).get("registry_events")
        if verdict_anchor_path(notebook_id).is_file() or (type(gate_events) is int and gate_events > len(events)):
            head = (f"the head anchor {anchor_path(notebook_id)} is missing while the notebook's verdict anchor or "
                    "gate shows it was anchored: the anchor was removed")
    verdicts, carries, jobs = read_anchor_entries(notebook_id)
    return head, verdict_problems(data, verdicts, carries, jobs)


def registry_root(notebook_id: str) -> Path:
    """observability/evidence/<notebook> (or RA_EVIDENCE_DIR/<notebook>): the canonical registry directory."""
    return evidence_dir() / notebook_id


def registry_path(notebook_id: str) -> Path:
    return registry_root(notebook_id) / REGISTRY_NAME


def schema2(notebook_id: str) -> bool:
    """Whether this notebook runs the plan-0002 evidence flow: decided by the existence of its evidence
    registry, never by a field in the actor-writable state file."""
    return registry_path(notebook_id).is_file()
