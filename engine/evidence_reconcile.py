#!/usr/bin/env python3
"""evidence_reconcile.py -- the ask path and the server-side audit of it (plan 0002 Phase E5 / E6).

`run_ask` is what `evidence.py ask` does: refuse early unless the registry allows an ask, run
`notebooklm ask --json` itself (the question after `--`, never `--new`), store the CLI's raw stdout under
`<registry>/asks/`, and register the answer through `evidence_flow.round_ask` in one transition (the tool
splits the sentences). The session never types an answer.

`reconcile` compares the notebook's server-side conversation (`notebooklm history --json`, the most recent
conversation, which `--new` would delete: the gate denies it) with the registry's asks, in both directions:
  - a server turn no registry ask holds (and that is neither pre-flow baseline nor acknowledged) is an
    UNRECORDED ask: someone asked out of band (a raw CLI call the gate did not see, the web UI, a script);
  - a registry ask no server turn holds is UNBACKED: its answer was typed or came from an older conversation.
Either raises an UNRECORDED_ASK escalation, which pauses the flow until the user decides (acknowledge, or retire
the claims that cite the unbacked asks). The first reconcile of a registry that holds no ask records every turn
already on the server as the pre-flow baseline.

`guarded` runs a reconcile inside the same transition as the step it guards: round open, round close and
every manifest build. A history that cannot be fetched refuses the step (loudly; nothing is written). The
pre-flow baseline is taken at `init` of a canonical registry (`record_baseline`), so an out-of-band turn between
init and the first round is reported, never baselined. Both the ask and the history run the trusted CLI
(`nblm.run_cli(trusted=True)`: ~/.local/bin/notebooklm, no override, no PATH lookup), so one fake CLI cannot
answer both.

Known limits (tracked): the history is fetched before the registry lock (an ask landing in between reads as
unbacked once); answers are matched by exact text (ask --json and history --json agreed in the Phase A
spike; drift is measured in Phase G); a turn key carries its index in the fetched window.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple, TypeVar

import evidence_draft as dr
import evidence_escalation as es
import evidence_flow as fl
import evidence_flow_state as fs
import nblm
from evidence_corpus import load_corpus
from evidence_flow_state import EscalationKind
from evidence_io import ProjectionFailed, Refused, atomic_write_bytes, now, sha256_bytes, sha256_text
from evidence_store import Registry

T = TypeVar("T")
HISTORY_LIMIT = 5000              # `history` defaults to 50 turns (Phase A spike d); one conversation never nears this
ASK_TIMEOUT = 300
ASK_TIMEOUT_MIN = 60              # pyreview Phase B: `--timeout 0` failed every ask on demand, before the server
# Plan 0004 B3 (G2 d-5: A3, A5, A6 came back with no citation markers): what `ask --cite` appends to a question.
CITATION_INSTRUCTION = ("\n\nCite the source passage for every factual statement in your answer with a bracketed "
                        "citation; if no source supports a statement, say so instead of making it.")
ASKS_DIR = "asks"


# --------------------------------------------------------------------------- the server side


def fetch_history(notebook: str) -> dict:
    """`notebooklm history --json` for the notebook, validated: {conversation_id, qa_pairs[{turn, question,
    answer}]}. Any failure is a refusal (the step it guards does not run)."""
    rc, out, err = nblm.run_cli(["history", "--json", "--limit", str(HISTORY_LIMIT), "--notebook", notebook],
                                trusted=True)
    if rc != 0:
        raise Refused(f"cannot reconcile against NotebookLM: `history` failed (exit {rc}): {nblm.redact(err)}; the step "
                      "waits until the server answers")
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise Refused(f"cannot reconcile: `history --json` returned non-JSON ({exc})") from exc
    pairs = data.get("qa_pairs") if isinstance(data, dict) else None
    if not isinstance(pairs, list) or not all(isinstance(p, dict) and isinstance(p.get("answer"), str)
                                              and isinstance(p.get("turn"), int) for p in pairs):
        raise Refused("cannot reconcile: `history --json` has no well-formed qa_pairs[{turn, question, answer}]")
    return {"conversation_id": data.get("conversation_id"), "qa_pairs": pairs}


def turn_key(conversation: object, pair: dict) -> str:
    """A server turn's identity on disk (baseline, acknowledged): conversation, turn number and the question's hash
    (plan 0004 B4, G2 d-1: a turn whose ask failed holds an empty answer at first and the server fills it later, so an
    answer-keyed acknowledgement re-raised the same turn as E2). A re-numbered window never matches an old key."""
    return f"{conversation}:{pair['turn']}:q{question_sha(_question_of(pair))}"


def legacy_turn_key(conversation: object, pair: dict) -> str:
    """The answer-keyed form registries before plan 0004 B4 stored; still recognised, never written."""
    return f"{conversation}:{pair['turn']}:{sha256_text(pair['answer'])[:16]}"


def question_sha(question: str) -> str:
    """The 16-hex question key shared by `turn_key` and the failed-ask records."""
    return sha256_text(question)[:16]


def _question_of(pair: dict) -> str:
    return str(pair.get("question") or "")


def _baseline_keys(history: dict) -> List[str]:
    return sorted(turn_key(history.get("conversation_id"), p) for p in history["qa_pairs"])


def reconcile(reg: Registry, history: dict) -> dict:
    """The comparison, pure: {conversation_id, turns, matched {ask: turn}, unrecorded [...], unbacked [...]}."""
    conv = history.get("conversation_id")
    rec = reg.flow.get("reconcile") or {}
    known = set(rec.get("baseline") or []) | set(rec.get("acknowledged_turns") or [])
    vouched = set(rec.get("acknowledged_asks") or [])
    pairs = list(history["qa_pairs"])
    keys = [turn_key(conv, p) for p in pairs]
    seen = {i for i, p in enumerate(pairs) if keys[i] in known or legacy_turn_key(conv, p) in known}
    by_answer: Dict[str, List[int]] = {}
    for i, p in enumerate(pairs):
        if i not in seen:                             # a baseline or acknowledged turn is never an ask's turn
            by_answer.setdefault(p["answer"], []).append(i)
    taken: Dict[int, str] = {}
    matched: Dict[str, int] = {}
    unbacked: List[dict] = []
    for aid, a in sorted(reg.asks.items(), key=lambda kv: fs.id_order(kv[0])):
        hit = _match(by_answer.get(a.get("answer"), []), pairs, taken, a.get("source") or {}, conv)
        if hit is not None:
            taken[hit] = aid
            matched[aid] = pairs[hit]["turn"]
            continue
        if aid in vouched:
            continue
        src_conv = (a.get("source") or {}).get("conversation_id")
        why = (f"from conversation {src_conv}, not the server's current one {conv} (history covers only the most "
               "recent conversation)" if src_conv and src_conv != conv else "no server turn holds this answer")
        unbacked.append({"ask": aid, "round": a.get("round"), "reason": why})
    free = [i for i in range(len(pairs)) if i not in taken and i not in seen]
    attempts = _attempts_for(rec, pairs, free)
    unrecorded = []
    for i in free:
        entry = {"key": keys[i], "turn": pairs[i]["turn"], "question": _question_of(pairs[i])[:400],
                 "answer_sha": sha256_text(pairs[i]["answer"])}
        if i in attempts:
            entry["attempt"] = attempts[i]
        unrecorded.append(entry)
    return {"conversation_id": conv, "turns": len(pairs), "matched": matched, "unrecorded": unrecorded,
            "unbacked": unbacked}


def _attempts_for(rec: dict, pairs: List[dict], free: List[int]) -> Dict[int, dict]:
    """{free turn index: the failed ask it matches}: the same question, each attempt naming at most one turn, the
    earliest, and only an attempt no card has named yet (plan 0004 B4). The match is shown on the UNRECORDED_ASK
    card, never acted on: pyreview Phase B showed a silent match let an actor force a failure (`--timeout`) to make an
    out-of-band turn disappear, so the turn stays UNRECORDED and the user acknowledges it with the attempt in view."""
    out: Dict[int, dict] = {}
    used: Set[str] = set()
    open_attempts = [f for f in rec.get("failed_asks") or [] if not f.get("named_by")]
    for i in free:
        q = question_sha(_question_of(pairs[i]))
        hit = next((f for f in open_attempts if f.get("question_sha") == q and f["id"] not in used), None)
        if hit is not None:
            used.add(hit["id"])
            out[i] = {k: hit.get(k) for k in ("id", "round", "at", "error")}
    return out


def record_failed_ask(reg: Registry, question: str, error: str) -> dict:
    """A failed `evidence.py ask` (plan 0004 B4, G2 d-2): the attempt, in the open round, where it counts against the
    round's ask cap like an ask (`evidence_flow.asks_allowed`). If the server kept the turn, the next reconcile raises
    UNRECORDED_ASK and its card names this attempt, so the user acknowledges it in one prompt."""
    rec = reg.flow.setdefault("reconcile", {})
    attempts = rec.setdefault("failed_asks", [])
    entry = {"id": f"X{len(attempts) + 1}", "round": reg.flow.get("open_round"), "question_sha": question_sha(question),
             "question": question[:400], "error": error[:400], "at": now()}
    attempts.append(entry)
    reg.flow_event("ask-failed", id=entry["id"], question_sha=entry["question_sha"])
    return entry


def _match(candidates: List[int], pairs: List[dict], taken: Dict[int, str], source: dict, conv: object
           ) -> Optional[int]:
    """The server turn an ask's answer matches: the one its recorded turn number names when the conversation is
    the same, else the earliest untaken one with the same answer text."""
    free = [i for i in candidates if i not in taken]
    if not free:
        return None
    if source.get("conversation_id") == conv:
        named = [i for i in free if pairs[i]["turn"] == source.get("turn_number")]
        if named:
            return named[0]
    return free[0]


def record_baseline(reg: Registry, history: dict) -> None:
    """At init of a canonical registry: every turn already on the server is the pre-flow baseline."""
    rec = reg.flow.setdefault("reconcile", {})
    rec["baseline"] = _baseline_keys(history)
    rec["baseline_at"] = now()
    reg.flow_event("reconcile-baseline", turns=len(rec["baseline"]), conversation_id=history.get("conversation_id"))


def apply(reg: Registry, history: dict) -> Optional[dict]:
    """Reconcile and record it in the flow (an event). Returns the UNRECORDED_ASK escalation it raised, or None.
    A registry created before Phase E (no baseline recorded, no ask, no round) takes the current turns as its
    baseline at its first reconcile; every registry `init` creates has one already."""
    rec = reg.flow.setdefault("reconcile", {})
    if "baseline" not in rec and not reg.asks and not reg.flow.get("rounds"):
        rec["baseline"] = _baseline_keys(history)
    result = reconcile(reg, history)
    rec.update(at=now(), conversation_id=result["conversation_id"], turns=result["turns"],
               matched=len(result["matched"]))
    esc = None
    if result["unrecorded"] or result["unbacked"]:
        esc = es.raise_escalation(reg, EscalationKind.UNRECORDED_ASK, conversation_id=result["conversation_id"],
                                  unrecorded=result["unrecorded"], unbacked=result["unbacked"])
        _spend_attempts(rec, result["unrecorded"], esc["id"])
    reg.flow_event("reconcile", turns=result["turns"], matched=len(result["matched"]),
                   unrecorded=len(result["unrecorded"]), unbacked=len(result["unbacked"]),
                   escalation=esc["id"] if esc else None)
    return esc


def _spend_attempts(rec: dict, unrecorded: List[dict], eid: str) -> None:
    """Mark every failed attempt a card named as spent (`named_by`), so it never names a later turn."""
    named = {t["attempt"]["id"] for t in unrecorded if t.get("attempt")}
    for f in rec.get("failed_asks") or []:
        if f["id"] in named:
            f["named_by"] = eid


def guarded(reg: Registry, history: dict, step: Callable[[], T]) -> Tuple[Optional[dict], Optional[T]]:
    """Reconcile, then run `step` only if nothing unrecorded or unbacked turned up: (escalation, step result)."""
    esc = apply(reg, history)
    if esc is not None:
        return esc, None
    return None, step()


def escalated_message(esc: dict, what: str) -> str:
    return (f"{what} NOT done: reconcile-history raised {esc['id']} UNRECORDED_ASK ({len(esc.get('unrecorded') or [])} "
            f"server turn(s) no ask holds, {len(esc.get('unbacked') or [])} ask(s) no server turn holds). The flow is "
            f"paused: `evidence.py escalation show {esc['id']}`, paste the card, ask the user, then `escalation resolve`.")


# --------------------------------------------------------------------------- the ask


def cli_identity() -> dict:
    """The CLI that answered (path, realpath, sha256, whether RA_NOTEBOOKLM_CLI chose it), without a second call."""
    path: Optional[str] = None
    real: Optional[str] = None
    digest: Optional[str] = None
    try:
        path = nblm.trusted_cli_path()
        real = str(Path(path).resolve())
        digest = sha256_bytes(Path(real).read_bytes())
    except (Refused, OSError):
        pass
    return {"path": path, "realpath": real, "sha256": digest, "override": bool(os.environ.get(nblm.CLI_ENV))}


def ask_cli(notebook: str, question: str, sources: List[str], timeout: int) -> Tuple[bytes, dict]:
    """Run the ask; (raw stdout bytes, parsed JSON). The question goes after `--` so it is never an option."""
    args = ["ask", "--json", "--notebook", notebook]
    for sid in sources:
        args += ["--source", sid]
    rc, out, err = nblm.run_cli([*args, "--", question], timeout=timeout, trusted=True)
    if rc != 0:
        raise Refused(f"notebooklm ask failed (exit {rc}): {nblm.redact(err)}. Nothing was registered")
    raw = out.encode("utf-8", "surrogatepass")
    try:
        parsed = json.loads(out)
    except ValueError as exc:
        raise Refused(f"notebooklm ask returned non-JSON ({exc}); nothing was registered") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("answer"), str) or not parsed["answer"].strip():
        raise Refused("notebooklm ask JSON has no answer text; nothing was registered")
    return raw, parsed


def _record_attempt(transition: Callable, question: str, error: str) -> Optional[str]:
    """Record a failed ask (`record_failed_ask`); its id, or None when the registry refuses the write (paused)."""
    try:
        return transition(lambda r, _c: record_failed_ask(r, question, error))[1]["id"]
    except ProjectionFailed:
        return "an X record (committed; run `evidence.py flow sync-gate`)"
    except Refused:
        return None


def run_ask(root: Path, transition: Callable, preflight: Callable[[Registry], None], question: str,
            sources: List[str], *, timeout: int = ASK_TIMEOUT, reask_of: Optional[str] = None,
            probe: Optional[str] = None) -> dict:
    """`evidence.py ask`: every refusal that can be made before the network (the canonical-registry, anchor and
    verdict-anchor preflight, then asks_allowed), the CLI call, the raw answer on disk, then one transition that
    registers it under the open round (round_ask re-checks under the lock). `reask_of` names the uncited ask a
    `--require-citations` re-ask repeats (plan 0004 B3); it is kept in the ask's source record."""
    if not question.strip():
        raise Refused("the question is empty")
    reg = Registry.load(root)
    notebook = reg.data.get("notebook")
    preflight(reg)
    ok, why = fl.asks_allowed(reg)
    if not ok:
        raise Refused(why)
    try:
        raw, parsed = ask_cli(str(notebook), question, sources, timeout)
    except Refused as exc:
        error = str(exc)
        xid = _record_attempt(transition, question, error)
        raise Refused(f"{error}. " + (f"The attempt is recorded as {xid} and counts against the round's ask cap: if "
                                      "the server kept the turn anyway, the next reconcile raises UNRECORDED_ASK naming "
                                      "it, for the user to acknowledge" if xid else "The registry refused the attempt "
                                      "record; the next reconcile reports any turn it left as UNRECORDED")
                      + "; its answer is never evidence: re-ask for an answer to use") from exc
    sha = sha256_bytes(raw)
    path = root / ASKS_DIR / f"raw-{sha[:16]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, raw)
    source = {"file": str(path), "answer_sha": sha, "format": "notebooklm-json", "via": "evidence.py ask",
              "conversation_id": parsed.get("conversation_id"), "turn_number": parsed.get("turn_number"),
              "references": len(parsed.get("references") or []), "sources": list(sources), "cli": cli_identity()}
    if reask_of:
        source["reask_of"] = reask_of
    # Plan 0003 C1: the citation list is kept on the ask (what `claim draft` works from) and its grounding health is
    # computed now, outside the registry lock, from the corpus the registry is pinned to.
    references = dr.compact_references(parsed.get("references"))
    grounding = dr.grounding_health(load_corpus(root), references, parsed["answer"])
    try:
        _, a = transition(lambda r, _c: fl.round_ask(r, parsed["answer"], question, source, references, grounding,
                                                     probe=probe))
    except ProjectionFailed:
        raise                              # registered: the ask is committed, only the gate projection failed
    except Refused as exc:
        error = str(exc)
        xid = _record_attempt(transition, question, error)
        raise Refused(f"{error}. The server already answered (conversation {parsed.get('conversation_id')}, turn "
                      f"{parsed.get('turn_number')}; raw answer kept at {path}) but nothing was registered; "
                      + (f"the attempt is recorded as {xid}, and " if xid else "")
                      + "the next reconcile-history reports that turn as UNRECORDED for the user to decide") from exc
    return a
