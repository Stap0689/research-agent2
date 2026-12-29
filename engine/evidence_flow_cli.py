#!/usr/bin/env python3
"""evidence_flow_cli.py -- the flow verbs of evidence.py: ask, reconcile-history (Phase E) and the round /
manifest / verdict / flow groups (plan 0002 Phase C).

  ask             (--question Q | --prompt-file F) [--source S]... the ask path (Phase E5): runs notebooklm ask
                  [--timeout N] [--cite | --require-citations]     --json itself, stores the raw answer and its
                                                                  references, prints the grounding health (plan
                                                                  0003 C1), registers it under the open round
  ask show        A [--sentences a-b] [--citations]               an ask's sentences, their claims and reference
                                                                  passages (C4); ask coverage A: sentences with claims
  reconcile-history                                               the server conversation against the asks (E6);
                                                                  anything unrecorded or unbacked escalates
  round open      --phase P --purpose TXT [--carry L]...          refused while a round, a remediation or a
                                                                  manifest is open
  round ask       --answer-file F [--question Q]                  register an answer file (offline / tests; the
                                                                  gate denies it in a schema-2 session, and an
                                                                  answer no server turn holds escalates)
  round eval      ASK --sufficiency T --grounding T --thin-spots L1,L2|none --contradiction T|none --phase-fit P
                                                                  the answer's bidirectional eval (the five checks)
  round close                                                     an eval per ask, every lead disposed
  round show      [N]                                             evals, claim coverage (informational), leads
  manifest build  --round N [--full] | --finding F | --findings | --remediate [V] | --tiebreak | --exit P | --critic
                  [--contest ID]...                               --round: the round's sample shard (--full: all);
                                                                  --remediate alone scopes every FAILED item
  manifest show   SHA                                             the manifest (at least 12 hex chars)
  manifest prompt SHA                                             the exact 3-line witness prompt
  manifest void   SHA --reason TXT                                void an OUTSTANDING manifest built on a wrong scope
  verdict ingest  --agent ID                                      the witness's own transcript; never a typed verdict
  verdict show    V
  recheck corpus                                                  after `dump --refresh`: re-derive, carry or
                                                                  release locks, re-pin
  flow next [--closing]                                           the one command to run next (plan 0006 D1)
  flow status                                                     rounds, manifests, remediation, escalations
  flow sync-gate                                                  rewrite the witness-state gate projection

Every transition rewrites the witness-state `gate` block (witness_state.update_gate) after the registry is
saved. `round open`, `round close` and `manifest build` reconcile the server-side history first, in the same
transition; an UNRECORDED_ASK escalation stops the step. Exit codes: 0 ok; 1 usage; 3 refused; 4 a verdict
whose computed result is FAIL.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, TypeVar

import evidence_brief as br
import evidence_draft as dr
import evidence_flow as fl
import evidence_flow_state as fs
import evidence_gate as gate
import evidence_next as nx
import evidence_recheck as rc
import evidence_reconcile as rcn
import evidence_store as st
import evidence_transcript as tr
import evidence_verdict as vd
import witness_state as ws
from evidence_claims import add_group, add_unlock_opt
from evidence_corpus import Corpus, add_corpus_opts, corpus_root, dump_lock_path, load_corpus
from evidence_io import (EXIT_HITS, EXIT_OK, EXIT_REFUSED, ProjectionFailed, Refused, Usage, decode, emit_json, locked,
                         printable, read_json)
from evidence_prepare import parse_sentences

T = TypeVar("T")


def _transition(args: argparse.Namespace, fn: Callable[[st.Registry, Optional[Corpus]], T], *,
                corpus: bool = False, paused_ok: bool = False) -> Tuple[st.Registry, T]:
    """One registry transition on the canonical registry, saved, then the gate projected (evidence_gate)."""
    return gate.transition(corpus_root(args), fn, corpus=corpus, paused_ok=paused_ok)


def _history(args: argparse.Namespace) -> dict:
    """The server history of the registry's notebook (fetched before the registry lock: a network call never
    holds it). The registry is read raw, only for its notebook id; the transition loads it properly."""
    doc = read_json(corpus_root(args) / st.REGISTRY_NAME, "registry")
    return rcn.fetch_history(str(doc.get("notebook") if isinstance(doc, dict) else ""))


def guarded(args: argparse.Namespace, what: str, step: Callable[[st.Registry, Optional[Corpus]], T], *,
            corpus: bool = False) -> T:
    """`step` inside a transition that first reconciles the server-side history (fetched before the lock): an
    UNRECORDED_ASK escalation is committed and the step is not run (refused, exit 3). `corpus` loads the corpus for
    the step (a build freezes its briefs, which render corpus text)."""
    history = _history(args)
    _, (esc, out) = _transition(args, lambda reg, c: rcn.guarded(reg, history, lambda: step(reg, c)), corpus=corpus)
    if esc is not None:
        raise Refused(rcn.escalated_message(esc, what))
    return out


# --------------------------------------------------------------------------- asks


def _print_ask(args: argparse.Namespace, a: dict, cite_hint: bool = False) -> int:
    """Print one registered ask. Plan 0006 A6 (R7: the dispatcher never reads an answer): by default the id, the
    sentence and reference counts, the grounding line and a line saying the sentences were not printed; with
    `--print-sentences` every sentence whole up to ASK_PRINT_FULL_MAX sentences, otherwise cut with a line saying so
    (plan 0005 B5). With `cite_hint`, the `--cite` hint when the answer carries no references and is not itself a
    re-ask (plan 0005 B3: `--cite` may lead)."""
    if args.json:
        emit_json(a)
        return EXIT_OK
    n = len(a["sentences"])
    tag = f" PROBE {a['probe']}" if a.get("probe") else ""
    refs = len(a.get("references") or [])
    print(f"{a['id']} round {a['round']}: {n} sentences, {refs} references (answer sha {a['answer_sha'][:12]}){tag}")
    if getattr(args, "print_sentences", False):
        cut = n > fs.ASK_PRINT_FULL_MAX
        for i, s in enumerate(a["sentences"], 1):
            print(printable(f"  {i:>3}  {s[:fs.ASK_PRINT_WIDTH] if cut else s}"))
        if cut:                                   # plan 0005 B5: never a silent truncation
            print(fs.truncation_line(a))
    else:
        print(f"  sentences not printed (the dispatcher never reads an answer; the ASK worker reads them from `ask show "
              f"{a['id']}`); `--print-sentences` prints them here")
    print(printable("  " + dr.health_line(a.get("grounding"))))
    uncited = not a.get("references") and not (a.get("source") or {}).get("reask_of")
    if cite_hint and uncited:
        print("  uncited; next time lead with --cite (one slot) or --require-citations (two slots)")
    if not a.get("eval"):
        print(f"  next: `manifest build --ask-job {a['id']}` (the ASK worker evaluates the answer and drafts its claims; "
              f"its output is applied as data)")
    return EXIT_OK


def _claims_by_sentence(reg: st.Registry, aid: str) -> Dict[int, List[str]]:
    """The active claims citing each sentence of an ask, by sentence number."""
    cited: Dict[int, List[str]] = {}
    for cid, c in reg.claims.items():
        o = c.get("origin") or {}
        if c.get("status") == st.STATUS_ACTIVE and o.get("ask") == aid:
            for n in o.get("sentences") or []:
                cited.setdefault(int(n), []).append(cid)
    return cited


def _ask_rows(reg: st.Registry, a: dict, numbers: List[int], citations: bool) -> List[dict]:
    """`ask show`: the chosen sentences, each with the claims citing it and (with --citations) the reference passages
    its citation markers point at (plan 0003 C4: the G1 draft.py helper, as a verb)."""
    by_n = dr.by_citation(dr.references_of(a)) if citations else {}
    cited = _claims_by_sentence(reg, a["id"])
    rows = []
    for k in numbers:
        if not 1 <= k <= len(a["sentences"]):
            raise Usage(f"{a['id']} has {len(a['sentences'])} sentences; {k} is out of range")
        s = a["sentences"][k - 1]
        passages = [{"citation": n, "sid": r["source_id"], "text": r["cited_text"]}
                    for n in dr.citation_numbers(s) for r in by_n.get(n, [])]
        rows.append({"n": k, "text": s, "claims": sorted(cited.get(k, []), key=fs.id_order),
                     "citations": passages if citations else None})
    return rows


def cmd_ask_show(args: argparse.Namespace) -> int:
    """One ask's sentences (all, or --sentences a-b) with the claims citing each and, with --citations, the reference
    passages behind its citation markers. Read-only."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        a = reg.get_ask(args.ask)
        numbers = parse_sentences(args.sentences) if args.sentences else list(range(1, len(a["sentences"]) + 1))
        rows = _ask_rows(reg, a, numbers, args.citations)
    if args.json:
        emit_json({"id": a["id"], "round": a.get("round"), "phase": a.get("phase"), "question": a.get("question"),
                   "grounding": a.get("grounding"), "sentences": rows})
        return EXIT_OK
    print(printable(f"{a['id']} round {a.get('round')} phase {a.get('phase')}: {len(a['sentences'])} sentences; "
                    f"question: {(a.get('question') or '')[:200]}"))
    print(printable("  " + dr.health_line(a.get("grounding"))))
    for row in rows:
        tag = f"claims {row['claims']}" if row["claims"] else "no claim"
        print(printable(f"  {row['n']:>3} [{tag}] {row['text']}"))
        for c in row["citations"] or []:
            print(printable(f"        [{c['citation']}] {c['sid'][:8]}: {c['text'][:220]}"))
    return EXIT_OK


def cmd_ask_coverage(args: argparse.Namespace) -> int:
    """Which sentences of an ask have claims (informational since plan 0003 B1: a sentence with no claim is no fault)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        a = reg.get_ask(args.ask)
        rows = _ask_rows(reg, a, list(range(1, len(a["sentences"]) + 1)), False)
    covered = [r["n"] for r in rows if r["claims"]]
    uncovered = [r["n"] for r in rows if not r["claims"]]
    if args.json:
        emit_json({"id": a["id"], "sentences": len(rows), "covered": covered, "uncovered": uncovered,
                   "claims": {r["n"]: r["claims"] for r in rows if r["claims"]}})
        return EXIT_OK
    print(f"{a['id']}: {len(rows)} sentences, {len(covered)} with claims, {len(uncovered)} without (informational: "
          "register what you will use)")
    for r in rows:
        if not r["claims"]:
            print(printable(f"  {r['n']:>3}  {r['text'][:140]}"))
    return EXIT_OK


def cmd_ask(args: argparse.Namespace) -> int:
    """The ask path: notebooklm runs here, the raw answer is stored, the answer is registered and split."""
    if (args.question is None) == (args.prompt_file is None):
        raise Usage("pass exactly one of --question Q, --prompt-file F")
    if args.timeout < rcn.ASK_TIMEOUT_MIN:
        raise Usage(f"--timeout must be at least {rcn.ASK_TIMEOUT_MIN} s (a shorter one only manufactures failed asks)")
    question = args.question if args.question is not None else decode(Path(args.prompt_file).expanduser().read_bytes())
    cited = question + rcn.CITATION_INSTRUCTION

    def ask(q: str, reask_of: Optional[str] = None) -> dict:
        return rcn.run_ask(corpus_root(args), lambda fn: _transition(args, fn), gate.preflight, q, args.source or [],
                           timeout=args.timeout, reask_of=reask_of, probe=getattr(args, "probe", None))
    a = ask(cited if args.cite else question)
    cite_hint = not (args.cite or args.require_citations)      # plan 0005 B3: the hint only when neither flag led
    if not args.require_citations or args.cite or a.get("references"):
        return _print_ask(args, a, cite_hint)
    # Plan 0004 B3: an uncited answer is registered (it is a server turn) and evaluated like any other; the re-ask is
    # its own ask, the same question with the citation instruction, linked to it by `reask_of` (with --json only the
    # re-ask is printed; its source names the first).
    if not args.json:
        _print_ask(args, a, cite_hint)
        print(f"  no citations: re-asking once with the citation instruction (--require-citations); {a['id']} still "
              "needs its own eval")
    try:
        again = ask(cited, reask_of=a["id"])
    except ProjectionFailed:
        raise
    except Refused as exc:                 # the uncited ask stays registered: say which one (pyreview Phase B)
        if args.json:
            emit_json({"ask": a, "reask": None, "reask_error": str(exc)})
            return EXIT_REFUSED
        raise Refused(f"{a['id']} is registered (uncited); the re-ask was refused: {exc}") from exc
    return _print_ask(args, again)


def cmd_reconcile_history(args: argparse.Namespace) -> int:
    """Reconcile the notebook's server conversation against the registry's asks, both directions."""
    history = _history(args)
    reg, esc = _transition(args, lambda r, _c: rcn.apply(r, history))
    if esc is not None:
        print(rcn.escalated_message(esc, "reconcile"), file=sys.stderr)
        return EXIT_REFUSED
    rec = reg.flow.get("reconcile") or {}
    print(f"reconciled: {rec.get('turns')} server turns in conversation {rec.get('conversation_id')}, {rec.get('matched')} "
          f"matched to asks, {len(rec.get('baseline') or [])} pre-flow baseline; nothing unrecorded or unbacked")
    return EXIT_OK


# --------------------------------------------------------------------------- rounds


def cmd_round_open(args: argparse.Namespace) -> int:
    """Open the next round of phase P."""
    rnd = guarded(args, "round open", lambda reg, _c: fl.round_open(reg, args.phase, args.purpose, args.carry or []))
    print(f"round {rnd['n']} OPEN (phase {rnd['phase']}): {rnd['purpose']}; carry {rnd['carry'] or 'none'}; "
          f"ask cap {fs.ROUND_ASK_CAP}")
    return EXIT_OK


def read_answer(path: Path) -> dict:
    """An answer file: the raw `notebooklm ask --json` output (its `answer` is used, the rest kept as
    provenance) or plain text. The sha is over the file's bytes, so the stored answer is traceable."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Refused(f"cannot read answer file {path}: {exc}") from exc
    text = decode(data)
    source = {"file": str(path), "answer_sha": hashlib.sha256(data).hexdigest(), "format": "text"}
    parsed = dr.parse_raw_answer(data)
    references: List[dict] = []
    if parsed is not None:
        source.update(format="notebooklm-json", conversation_id=parsed.get("conversation_id"),
                      turn_number=parsed.get("turn_number"), references=len(parsed.get("references") or []))
        text = parsed["answer"]
        references = dr.compact_references(parsed.get("references"))
    if not text.strip():
        raise Refused(f"answer file {path} holds no answer text")
    return {"answer": text, "source": source, "references": references}


def cmd_round_ask(args: argparse.Namespace) -> int:
    """Register one answer under the open round; prints its numbered sentences and the grounding health of its
    citation list (plan 0003 C1)."""
    got = read_answer(Path(args.answer_file).expanduser())
    grounding = dr.grounding_health(load_corpus(corpus_root(args)), got["references"], got["answer"])
    _, a = _transition(args, lambda reg, _c: fl.round_ask(reg, got["answer"], args.question, got["source"],
                                                         got["references"], grounding))
    return _print_ask(args, a)


def _thin_spots(value: str) -> List[str]:
    """`none` or a comma list of lead ids."""
    if value.strip().lower() == "none":
        return []
    ids = [x.strip() for x in value.split(",") if x.strip()]
    bad = [x for x in ids if not re.fullmatch(r"L[0-9]{1,6}", x)]
    if not ids or bad:
        raise Usage(f"--thin-spots takes `none` or lead ids like L3,L4; got {bad or value!r}")
    return ids


def cmd_round_eval(args: argparse.Namespace) -> int:
    """Record one ask's bidirectional eval (plan 0003 B1): the five checks of the methodology, stored on the ask."""
    record = {"sufficiency": args.sufficiency, "grounding": args.grounding, "thin_spots": _thin_spots(args.thin_spots),
              "contradiction": args.contradiction, "phase_fit": args.phase_fit}
    _, a = _transition(args, lambda reg, _c: fl.round_eval(reg, args.ask, record, args.unlock))
    e = a["eval"]
    print(printable(f"{a['id']} eval recorded (hash {a['hash'][:12]}): thin spots {e['thin_spots'] or 'none'}; "
                    f"contradiction {e['contradiction'][:80]!r}; phase fit {e['phase_fit']}"))
    if line := fs.truncation_line(a):
        print(line)
    return EXIT_OK


def cmd_round_close(args: argparse.Namespace) -> int:
    """Close the open round (an eval per ask and disposed leads are checked; every problem is listed on refusal)."""
    rnd = guarded(args, "round close", lambda reg, _c: fl.round_close(reg))
    print(f"round {rnd['n']} CLOSED: asks {rnd['asks']}")
    return EXIT_OK


def cmd_round_show(args: argparse.Namespace) -> int:
    """A round's evals, claim coverage (informational) and close problems (the open round by default)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        n = args.n if args.n is not None else reg.flow.get("open_round")
        if n is None:
            raise Usage("no round is open; pass a round number")
        rnd = fl.round_record(reg, n)
        per_ask = fl.coverage(reg, rnd)
        problems = fl.close_problems(reg, rnd)
        attempts = fs.round_attempts(reg.flow, n)
    out = {"round": rnd, "coverage": per_ask, "problems": problems, "attempts": attempts}
    if args.json:
        emit_json(out)
        return EXIT_OK
    print(f"round {n} {rnd['status']} (phase {rnd['phase']}): {rnd['purpose']}")
    for aid, row in per_ask.items():
        e = row["eval"]
        print(printable(f"  {aid}: {row['sentences']} sentences; claims on {row['covered']}"
                        + (f"; skipped {row['skipped']}" if row["skipped"] else "")
                        + (f"; eval: thin spots {e['thin_spots'] or 'none'}, phase fit {e['phase_fit']}" if e
                           else "; NO EVAL")))
    for f in attempts:                        # plan 0005 B2: the attempts the cap counts, under the asks
        print(printable(f"  {f['id']}: failed attempt at {f.get('at')} (counts against the cap): {str(f.get('error'))[:120]}"))
    for p in problems:
        print(printable(f"  PROBLEM: {p}"))
    return EXIT_OK


# --------------------------------------------------------------------------- manifests


def _manifest_line(m: dict) -> str:
    counts = {key: len(m["scope"].get(key, {})) for _, key in fs.SCOPE_KEYS}
    return (f"manifest {m['sha'][:12]} {m['role']} phase {m['phase']} round {m['round']} shard {m['shard'][0]}/"
            f"{m['shard'][1]}: {counts}; locked context {len(m['locked_context'])}")


def cmd_manifest_build(args: argparse.Namespace) -> int:
    """Build the ROUND (the round's sample shard, or every candidate with --full), FINDING (one finding, or every
    active one), REMEDIATION (one verdict, or every FAILED item when --remediate carries no verdict), TIEBREAK, EXIT or
    CRITIC manifest(s); locked unchanged, RETIRED and PENDING-graded items never enter a scope. Plan 0006: `--ask-job
    A<n>` builds the ASK worker's manifest(s) over one ask (the draft runs inside the build)."""
    contest = args.contest or []
    if contest and args.remediate is None:
        raise Usage("--contest applies to --remediate")
    if args.full and args.round is None:
        raise Usage("--full applies to --round")
    if getattr(args, "rejects", None) and not getattr(args, "ask_job", None):
        raise Usage("--rejects J<k> applies to --ask-job A<n> (the claims-only rebuild over the rows that job rejected)")
    if getattr(args, "eval_only", False) and not getattr(args, "ask_job", None):
        raise Usage("--eval-only applies to --ask-job A<n> (the EVAL-only rebuild for an ask whose claims committed)")
    if getattr(args, "eval_only", False) and getattr(args, "rejects", None):
        raise Usage("--eval-only and --rejects are two different rebuilds; give one")
    vid = None if args.remediate in (None, "all") else args.remediate

    def build(reg: st.Registry, corpus: Optional[Corpus]) -> List[dict]:
        built = _build(reg, corpus)
        br.freeze(reg, corpus, built)               # plan 0005: the pages every witness of this build will read
        return built

    def _build(reg: st.Registry, corpus: Optional[Corpus]) -> List[dict]:
        if args.round is not None:
            return fl.build_round(reg, args.round, sample=not args.full)
        if args.finding is not None or args.findings:
            return fl.build_finding(reg, args.finding)
        if args.remediate is not None:
            return fl.build_remediation(reg, vid, contest)
        if args.tiebreak:
            return fl.build_tiebreak(reg)
        if args.critic:
            return fl.build_critic(reg)
        if getattr(args, "ask_job", None):
            return fl.build_ask_job(reg, corpus, args.ask_job, getattr(args, "rejects", None),
                                    eval_only=getattr(args, "eval_only", False))
        if getattr(args, "dispose_job", False):
            return fl.build_dispose_job(reg)
        if getattr(args, "remediate_job", False):
            return fl.build_remediate_job(reg)
        if getattr(args, "cover_job", None):
            return fl.build_cover_job(reg, args.cover_job)
        if getattr(args, "findings_job", False):
            return fl.build_findings_job(reg)
        return fl.build_exit(reg, args.exit)
    built = guarded(args, "manifest build", build, corpus=True)
    if args.json:
        emit_json(built)
        return EXIT_OK
    if not built:
        print("nothing to witness: the remediation closed (every FAILED item was retired and its successors are locked)")
        return EXIT_OK
    pin = witness_pin(args)
    for m in built:
        print(_manifest_line(m) + (f"; in-round cycle {m['cycle']} of {fs.ROUND_STALL_AT}" if m.get("cycle") else "")
              + (f"; SAMPLE {m['sample']['size']} of {m['sample']['of']} (seed {m['sample']['seed']}; non-blocking)"
                 if m.get("sample") else "") + _job_note(m))
        print("  " + fs.render_prompt(m).replace("\n", "\n  "))
        print("  " + fs.spawn_line(pin))
    return EXIT_OK


def _job_note(m: dict) -> str:
    """`; job ASK on A4: section eval+claims, specs 1-40 of 148` for a worker manifest (plan 0006), `; job DISPOSE on
    round 2: 3 leads [...]` for a DISPOSE one, else nothing."""
    job = m.get("job")
    if not job:
        return ""
    if m["role"] == fs.Role.DISPOSE:
        return f"; job DISPOSE on round {job.get('round')}: {len(job.get('leads') or [])} leads {job.get('leads')}"
    if m["role"] == fs.Role.REMEDIATE:
        return (f"; job REMEDIATE over {len(job.get('items') or [])} FAILED item(s) {job.get('items')} of verdict(s) "
                f"{job.get('verdicts')}")
    if m["role"] == fs.Role.COVER:
        return (f"; job COVER on {job.get('phase')} territory v{(job.get('territory') or {}).get('version')}: "
                f"{len(job.get('threads') or [])} thread(s) to back from {len(m['scope'].get('claims') or {})} claim(s) "
                f"and {len(m['scope'].get('leads') or {})} BOUNDARY lead(s)")
    if m["role"] == fs.Role.FINDINGS:
        return (f"; job FINDINGS over {len(m['scope'].get('claims') or {})} graded claim(s) of every phase; "
                f"{len(job.get('existing') or [])} finding(s) exist already")
    total = ((job.get("stage") or {}).get("draft") or {}).get("specs", 0)
    lo, hi = job.get("specs") or [0, 0]
    specs = f"specs {lo}-{hi} of {total}" if hi else ("no specs (eval-only: the claims committed on an earlier job)"
                                                      if job.get("section") == fs.SECTION_EVAL else "no specs (the draft located nothing)")
    if job.get("rejects"):
        specs = f"the {len((job.get('stage') or {}).get('claims') or [])} spec(s) {job['rejects']} rejected"
    return f"; job {m['role']} on {job.get('ask')}: section {job.get('section')}, {specs}"


def witness_pin(args: argparse.Namespace) -> Optional[str]:
    """The run's witness model pin, read after a build (plan 0005 A5)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        return fs.witness_model(reg.flow)


def cmd_manifest_void(args: argparse.Namespace) -> int:
    """Void an OUTSTANDING manifest built on a wrong scope (plan 0003 A12); ingest refuses it by name. An EXIT shard
    voided after a sibling's verdict settles its build's exit count (tracker 0015 a-1, `vd.void_manifest`)."""
    _, rec = _transition(args, lambda reg, _c: vd.void_manifest(reg, args.sha, args.reason or ""))
    print(f"manifest {rec['manifest']['sha'][:12]} VOID: {rec['void_reason']}; rebuild for a fresh witness")
    return EXIT_OK


def cmd_manifest_show(args: argparse.Namespace) -> int:
    """One manifest record: scope ids with hashes, status and verdict."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        rec = fl.find_manifest(reg, args.sha)
    if args.json:
        emit_json(rec)
    else:
        m = rec["manifest"]
        print(_manifest_line(m) + f"; {rec['status']}" + (f" -> {rec['verdict']}" if rec["verdict"] else ""))
        for _, key in fs.SCOPE_KEYS:
            for iid, h in m["scope"].get(key, {}).items():
                print(f"  {iid} {h[:12]}")
    return EXIT_OK


def cmd_manifest_prompt(args: argparse.Namespace) -> int:
    """Print exactly the prompt the witness Agent call must carry (nothing else on stdout; the spawn line, which names
    the witness model pin, goes to stderr)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        rec = fl.find_manifest(reg, args.sha)
        pin = fs.witness_model(reg.flow)
    print(fs.render_prompt(rec["manifest"]))
    print(fs.spawn_line(pin), file=sys.stderr)
    return EXIT_OK


# --------------------------------------------------------------------------- verdicts, recheck, status


def cmd_verdict_ingest(args: argparse.Namespace) -> int:
    """Ingest the verdict of the witness agent ID from its own transcript; exit 4 when the computed
    result is FAIL (failed, disputed, stale, invalid, ignored or unjudged items). An INFRA_STOP (plan 0004 A4) records a
    death, no verdict, and exits 0: the manifest stays OUTSTANDING for a retry."""
    run = tr.read_witness(args.agent)
    _, v = gate.transition(corpus_root(args), lambda reg, corpus: vd.ingest(reg, corpus, run, reread=bool(args.reread)),
                           corpus=True, ignore=fs.INGEST_IGNORES)
    if args.json:
        emit_json(v)
        # None: an INFRA_STOP, no verdict; APPLIED: a worker job (plan 0006) whose every section applied
        return EXIT_OK if v["result"] in ("PASS", None, fs.JOB_APPLIED) else EXIT_HITS
    if v.get("kind") == "job":                    # plan 0006: a worker's output, applied as data
        import evidence_worker as wk  # noqa: PLC0415 -- the worker stack only on this path
        print(printable(wk.job_line(v, str(v.get("notebook")), root=corpus_root(args))))
        for r in v.get("rejected") or []:
            print(printable(f"  rejected {r.get('section')}: {r.get('problem')}"))
        return EXIT_OK if v["result"] == fs.JOB_APPLIED else EXIT_HITS
    if v.get("stop_class") == tr.STOP_INFRA:
        print(printable(f"INFRA_STOP: agent {v['agent']} on manifest {v['manifest'][:12]} died ({v['error']}); no verdict. "
                        f"The manifest stays OUTSTANDING: spawn a fresh witness with the same prompt (`manifest prompt "
                        f"{v['manifest'][:12]}`)"))
        return EXIT_OK
    else:
        tally = dict(Counter(o["outcome"] for o in v["outcomes"].values()))
        print(f"{v['id']} {v['role']} {v['result']} from agent {v['agent']} (manifest {v['manifest'][:12]}): {tally}")
        for iid, o in v["outcomes"].items():
            if o["outcome"] not in (fs.Outcome.LOCKED, fs.Outcome.PASS_RECORDED):
                print(printable(f"  {iid} {o['outcome']} {o.get('reason') or ''} {o.get('problem') or ''}".rstrip()))
        for o in v["logged"]:
            print(printable(f"  logged {o.get('id')} {o['outcome']} {o.get('problem') or ''}".rstrip()))
        if v.get("refused"):
            cost = ("it costs no exit FAIL or cycle (the first refusal in a row on its scope)" if v.get("free_refusal")
                    else "a second refusal in a row on its scope: it costs its cycle and counts as an exit FAIL")
            print(printable(f"  REFUSED ({v.get('stop_class')}): {v['refused']}. It judged nothing; {cost}. Rebuild the "
                            "manifest and spawn a fresh witness"))
    return EXIT_OK if v["result"] == "PASS" else EXIT_HITS


def cmd_verdict_show(args: argparse.Namespace) -> int:
    """One ingested verdict record as JSON."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        v = reg.flow["verdicts"].get(args.id)
    if v is None:
        raise Usage(f"no verdict {args.id}")
    emit_json(v)
    return EXIT_OK


def cmd_recheck_corpus(args: argparse.Namespace) -> int:
    """Re-derive every active claim against the refreshed corpus, carry clean locks, release the rest,
    re-pin. Takes the dump lock, then the registry lock."""
    root = corpus_root(args)
    with locked(dump_lock_path(root)):
        corpus = load_corpus(root)
        with gate.transaction(root, scratch_ok=True) as reg:   # T-0003-c-R1: projected under the lock
            if not gate.runs_flow(reg):
                gate.preflight(reg)                             # a pre-flow registry too, as before (a flow one already is)
            summary = rc.recheck_corpus(reg, corpus)
            if summary is None:
                reg.discard()                                   # nothing to recheck: nothing written
    if summary is None:
        print("corpus is the one the registry pinned; nothing to recheck")
        return EXIT_OK
    if args.json:
        emit_json(summary)
    else:
        print(f"recheck: {summary['claims']} claims, {summary['clean']} clean, reopened {summary['reopened']}; "
              f"locks carried {len(summary['carried'])}, released {len(summary['released'])}; stable sha "
              f"{'unchanged' if summary['stable_unchanged'] else 'changed'}")
        for cid, problems in summary["problems"].items():
            for p in problems:
                print(printable(f"  {cid} REOPENED: {p}"))
    return EXIT_OK


def cmd_flow_status(args: argparse.Namespace) -> int:
    """Rounds, samples, the point of use and the unwitnessed exploration items, manifests, verdicts, remediation,
    CONTESTED items, premise_moved flags, in-round cycles, escalations and every item's review state."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        out = fl.flow_status(reg)
        out["anchors"] = _anchors(reg)
        out["witness_model"] = fs.witness_models(reg.flow)
    if args.json:
        emit_json(out)
        return EXIT_OK
    g = out["gate"]
    attempts = g.get("round_attempts") or []
    asks = f"{g['round_asks']}" + (f"(+{len(attempts)} X)" if attempts else "")      # plan 0005 B2: `asks 4(+1 X)/5`
    print(f"flow {g['notebook']}: open round {g['open_round']} (asks {asks}/{g['round_ask_cap']}); "
          f"remediation {'OPEN ' + str(g['remediation_failed']) if g['remediation_open'] else 'none'}; outstanding "
          f"{g['outstanding_manifests']}; escalation {g['escalation'] or 'none'}; asks allowed {g['asks_allowed']}")
    print(f"  items by review state {dict(Counter(out['review'].values()))}; verdicts {out['verdicts']}")
    wm = out["witness_model"]
    print(printable(f"  witness model: {('pin ' + wm['pin']) if wm['pin'] else 'inherit'}; observed "
                    + (", ".join(f"{k} ({n} runs)" for k, n in wm["observed"].items()) or "none yet")))
    for line in _outstanding_lines(out) + _job_lines(out):
        print(line)
    for aid, rows in (out.get("unrebuilt_rejects") or {}).items():       # plan 0006 F2 (G5 E-2): never silent
        print(f"  {aid}: spec(s) still owed a claim row {sum(rows.values())} ("
              + ", ".join(f"{jid} {n}" for jid, n in rows.items()) + "); `flow next` row 9 offers each job in order")
    if out.get("contested"):
        print(f"  CONTESTED (a FAIL contradicted a prior PASS): {sorted(out['contested'], key=fs.id_order)}; "
              "settle them with `manifest build --tiebreak`")
    if out.get("premise_moved"):
        print(f"  premise moved (locked inferences whose premise was regraded; `claim affirm C` or regrade with --unlock): "
              f"{sorted(out['premise_moved'], key=fs.id_order)}")
    for line in _use_lines(out):
        print(line)
    if out.get("cycles"):
        print("  in-round cycles: " + ", ".join(f"round {n} {c['cycles']}/{c['ceiling']}" for n, c in out["cycles"].items()))
    print(f"  completeness certified {g['completeness_certified']}; terminated {g['terminated']}")
    a = out["anchors"]
    if a.get("problem"):
        line = f"  anchors: {a['problem']}"
    else:
        extends = "extends it" if a["extends"] else "DOES NOT extend it"
        line = (f"  anchors: head {str(a['head'])[:12]} at {a['head_events']} events (registry {a['registry_events']} "
                f"events, {extends}); verdict anchor {a['verdicts']} verdict(s)")
    print(printable(line))
    return EXIT_OK


def _age(iso: Optional[str]) -> str:
    """`3h12m` since an ISO timestamp, or `?`."""
    from datetime import datetime, timezone  # noqa: PLC0415
    try:
        then = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "?"
    mins = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    return f"{mins // 60}h{mins % 60:02d}m"


def _outstanding_lines(out: dict) -> List[str]:
    """Every OUTSTANDING manifest with its age and recorded witness deaths (plan 0004 A7: the first read on resume)."""
    lines = []
    for sha12, m in sorted(out["manifests"].items(), key=lambda kv: str(kv[1].get("built_at"))):
        if m["status"] != fs.OUTSTANDING:
            continue
        lines.append(f"  outstanding {sha12} {m['role']} phase {m.get('phase')} built {m.get('built_at')} "
                     f"({_age(m.get('built_at'))} ago)"
                     + (f"; {m['died']} witness(es) died (INFRA_STOP): spawn a fresh one with `manifest prompt {sha12}`"
                        if m.get("died") else "; its witness may still be running, or its stop was never ingested "
                                              "(`verdict ingest --agent <id>`)"))
    return lines


def _job_lines(out: dict) -> List[str]:
    """Every worker job of `flow status` (plan 0006), one line each: what it applied, what it rejected, its refusal."""
    lines = []
    for jid, j in out.get("jobs", {}).items():
        applied = j.get("applied") or {}
        ev, cl_, d = applied.get("eval") or {}, applied.get("claims") or {}, applied.get("dispositions") or {}
        rm = applied.get(fs.SECTION_REMEDIATE) or {}
        parts = []
        if ev:
            parts.append(f"eval, leads +{len(ev.get('leads_added') or [])}, misreadings {ev.get('misreadings')}")
        if cl_:
            parts.append(f"claims {len(cl_.get('committed') or [])} imported, {cl_.get('rejected', 0)} rejected, "
                         f"{len(cl_.get('pruned') or [])} pruned")
        if d:
            parts.append(f"{len(d.get('disposed') or {})} leads disposed, undisposed {d.get('undisposed') or 'none'}")
        if rm:
            parts.append(f"{len(rm.get('items') or {})} item(s) remediated, contested {sorted(rm.get('contested') or {}) or 'none'}, "
                         f"unaddressed {rm.get('unaddressed') or 'none'}")
        summary = (": " + "; ".join(parts)) if parts else ""
        lines.append(printable(f"  {jid} {j['role']} {j['result']} on {j.get('item')} (manifest {j['manifest']}){summary}"
                               + (f"; rejected {j['rejected']}" if j.get("rejected") else "")
                               + (f"; REFUSED: {str(j['refused'])[:100]}" if j.get("refused") else "")))
    return lines


def _use_lines(out: dict) -> List[str]:
    """The sample and point-of-use lines of `flow status` (plan 0003 B2/D1)."""
    lines = [f"  round {smp['round']} sample {sha12}: {smp['size']} of {smp['of']} items, seed {smp['seed']}, {smp['status']}"
             + (f" -> {smp['verdict']}" if smp.get("verdict") else "") for sha12, smp in out.get("samples", {}).items()]
    if out.get("unsampled_rounds"):
        lines.append(f"  rounds closed with no witness build (build their sample before the next round or an exit): "
                     f"{out['unsampled_rounds']}")
    use = out["point_of_use"]
    lines.append(f"  point of use: {use['items']} items, unlocked {use['unlocked'] or 'none'}"
                 + (f", premise moved {use['premise_moved']}" if use["premise_moved"] else "")
                 + f"; unwitnessed exploration items {len(out['unwitnessed_exploration'])}")
    return lines


def _anchors(reg: st.Registry) -> dict:
    """The head and verdict anchors as the CLI reads them (T-0002-f-18): the actor cannot list the anchor
    directory (the gate denies it), so `flow status` reports what is anchored and whether the registry extends it."""
    nb = str(reg.data.get("notebook"))
    try:
        anchor = ws.read_anchor(nb)
        verdicts = ws.anchored_verdicts(nb)
    except Refused as exc:
        return {"problem": str(exc)}
    if anchor is None:
        return {"problem": "no head anchor yet (the first flow transition writes it)"}
    return {"head": anchor.get("head"), "head_events": anchor.get("events"), "registry_events": len(reg.data["events"]),
            "extends": ws.anchor_problem(anchor, reg.data["events"]) is None, "verdicts": len(verdicts)}


def cmd_job_show(args: argparse.Namespace) -> int:
    """One ingested worker job record (plan 0006) as JSON: what it applied, what it rejected, its proof of read and cost.
    A read verb a worker may run."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        j = fs.jobs(reg.flow).get(args.id)
    if j is None:
        raise Usage(f"no job {args.id}")
    emit_json(j)
    return EXIT_OK


def cmd_flow_next(args: argparse.Namespace) -> int:
    """`flow next [--closing]` (plan 0006 D1): the one command to run next, from the registry and the witness state (its
    `methodology_loaded`), never from memory. `--closing` takes row 10's one alternative: the round's purpose is answered,
    dispose its leads and close it instead of asking again. `--json` carries the row and state a test asserts on."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        nb = str(reg.data.get("notebook"))
        step = nx.next_step(reg, nx.session_state(nb), closing=bool(args.closing))
    if args.json:
        emit_json(nx.as_json(step))
        return EXIT_OK
    for line in nx.render(step):
        print(printable(line))
    return EXIT_OK


def cmd_flow_sync_gate(args: argparse.Namespace) -> int:
    """Rewrite the witness-state gate from the canonical registry (after a failed projection)."""
    with st.open_registry(corpus_root(args), write=False) as reg:
        path = gate.project_gate(reg)
    print(f"gate projected to {path}")
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def _register_round(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("open")
    p.add_argument("--phase", required=True)
    p.add_argument("--purpose", required=True)
    p.add_argument("--carry", action="append", help="a lead carried into this round (it must be chased)")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_round_open)
    p = g.add_parser("ask")
    p.add_argument("--answer-file", required=True)
    p.add_argument("--question")
    _add_print_sentences(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_round_ask)
    p = g.add_parser("eval")
    p.add_argument("ask")
    p.add_argument("--sufficiency", required=True, help="did the answer fully address the question")
    p.add_argument("--grounding", required=True, help="does it cite specific sources or answer generically")
    p.add_argument("--thin-spots", required=True, help="the leads naming the gaps it revealed (L3,L4) or none")
    p.add_argument("--contradiction", required=True, help="the conflict with prior answers, or none")
    p.add_argument("--phase-fit", required=True, help="the sub-phase the research is in after this answer (3A, 3B, ...)")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_round_eval)
    p = g.add_parser("close")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_round_close)
    p = g.add_parser("show")
    p.add_argument("n", nargs="?", type=int)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_round_show)


def _register_manifest(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("build")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--round", type=int, help="the round's calibration sample shard (one per round, non-blocking)")
    mode.add_argument("--finding", help="a finding with its unlocked supports, againsts and their premises")
    mode.add_argument("--findings", action="store_true", help="every active finding")
    mode.add_argument("--remediate", nargs="?", const="all",
                      help="remediate the FAILs of one verdict id, or (no value) every FAILED item across verdicts")
    mode.add_argument("--tiebreak", action="store_true", help="every CONTESTED item (a FAIL that contradicted a prior PASS)")
    mode.add_argument("--exit", help="a phase to exit")
    mode.add_argument("--critic", action="store_true", help="the completeness CRITIC over the whole registry (every "
                                                             "phase closed, every item at the point of use locked)")
    mode.add_argument("--ask-job", metavar="A<n>", help="plan 0006: the ASK worker over one ask of the open round (its "
                                                        "eval and drafted claims; the draft runs inside the build)")
    mode.add_argument("--dispose-job", action="store_true",
                      help="plan 0006: the DISPOSE worker over the open round's OPEN and carried DEFERRED leads")
    mode.add_argument("--remediate-job", action="store_true",
                      help="plan 0006: the REMEDIATE worker over every FAILED item still unchanged since its FAIL (it "
                           "re-reads each whole and proposes one fix per item; `--remediate` then judges the fixes)")
    mode.add_argument("--cover-job", metavar="PHASE",
                      help="plan 0006 H3: the COVER worker over a mapped phase's threads still to chase (it backs each "
                           "COVERED or BOUNDARY from the claims the phase holds, or leaves it OPEN for a chase round)")
    mode.add_argument("--findings-job", action="store_true",
                      help="plan 0006 K: the FINDINGS worker over every graded claim once every phase is CLOSED (it drafts "
                           "the findings the deliverable rests on; the FINDING witness judges each; then the CRITIC)")
    p.add_argument("--rejects", metavar="J<k>", help="with --ask-job: a claims-only rebuild over the rows job J<k> rejected")
    p.add_argument("--eval-only", action="store_true",
                   help="with --ask-job: plan 0006 F3, the EVAL-only rebuild for an ask whose claim rows committed while "
                        "its EVAL section was refused (nothing is re-drafted or re-imported)")
    p.add_argument("--full", action="store_true", help="with --round: every candidate of the round, sharded")
    p.add_argument("--contest", action="append", help="a FAILED item put before a fresh witness unchanged")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_manifest_build)
    for name, func in (("show", cmd_manifest_show), ("prompt", cmd_manifest_prompt)):
        p = g.add_parser(name)
        p.add_argument("sha")
        add_corpus_opts(p)
        p.set_defaults(func=func)
    p = g.add_parser("void")
    p.add_argument("sha")
    p.add_argument("--reason", required=True, help="why the manifest's scope is wrong (a failed import, a stale set)")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_manifest_void)


def _register_verdict(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("ingest")
    p.add_argument("--agent", required=True, help="the witness agent id the Agent tool returned")
    p.add_argument("--reread", action="store_true",
                   help="re-read a worker run the recorder refused on procedure (plan 0006 K): its output applies if the "
                        "reader now accepts it; the new job supersedes the refused one; once per run")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_verdict_ingest)
    p = g.add_parser("show")
    p.add_argument("id")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_verdict_show)


def _register_asks(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("ask", help="ask the notebook (runs notebooklm itself; the only ask path in a schema-2 session); "
                                   "`ask show A<n>` and `ask coverage A<n>` read an ask back")
    p.add_argument("--question")
    p.add_argument("--prompt-file")
    p.add_argument("--source", action="append", help="limit to a source id (repeatable)")
    p.add_argument("--timeout", type=int, default=rcn.ASK_TIMEOUT)
    p.add_argument("--cite", action="store_true", help="append the citation instruction to the question (plan 0004 B3)")
    p.add_argument("--require-citations", action="store_true",
                   help="when the answer carries no citations, register it and re-ask once with the citation instruction")
    p.add_argument("--probe", choices=list(fs.PROBE_KINDS),
                   help="tag the ask as a disconfirmation probe (plan 0005 B8: the judging exit of phase "
                        f"{fs.CENTRAL_PHASE} needs one `falsification` probe of that phase); printed on its card")
    _add_print_sentences(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_ask)
    # Read-only sub-verbs under `ask` (plan 0003 C4); the bare `ask --question` keeps its defaults, each sub-verb sets
    # its own func (argparse lets the sub-verb's defaults win on 3.9 and 3.13).
    inner = p.add_subparsers(dest="ask_cmd", parser_class=type(p))
    s = inner.add_parser("show", help="an ask's sentences with their claims and, with --citations, their reference passages")
    s.add_argument("ask")
    s.add_argument("--sentences", help="a range, 2,3-5 (default: all)")
    s.add_argument("--citations", action="store_true", help="show the reference passages each citation marker points at")
    add_corpus_opts(s, suppress=True)         # an option given before the sub-verb must survive (pyreview Phase C)
    s.set_defaults(func=cmd_ask_show)
    s = inner.add_parser("coverage", help="which sentences of an ask have claims (informational)")
    s.add_argument("ask")
    add_corpus_opts(s, suppress=True)
    s.set_defaults(func=cmd_ask_coverage)
    p = sub.add_parser("reconcile-history", help="the server conversation against the registry's asks")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_reconcile_history)


def _add_print_sentences(p: argparse.ArgumentParser) -> None:
    p.add_argument("--print-sentences", action="store_true",
                   help="print every sentence of the answer (plan 0006 R7: by default only the counts and the grounding "
                        "line print; a worker reads the sentences)")


def register(sub: argparse._SubParsersAction) -> None:
    """Register ask, reconcile-history and the round, manifest, verdict, job, recheck and flow verb groups."""
    _register_asks(sub)
    _register_round(add_group(sub, "round", "rounds: open, ask, eval, close, show"))
    _register_manifest(add_group(sub, "manifest", "witness manifests: build, show, prompt"))
    _register_verdict(add_group(sub, "verdict", "witness verdicts: ingest (from the transcript), show"))
    g = add_group(sub, "job", "worker jobs (plan 0006): show")
    p = g.add_parser("show")
    p.add_argument("id")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_job_show)
    # the `recheck` group (recheck --manifest | recheck corpus) is registered by evidence_phase_cli
    g = add_group(sub, "flow", "flow: next, status, sync-gate")
    for name, func in (("status", cmd_flow_status), ("sync-gate", cmd_flow_sync_gate)):
        p = g.add_parser(name)
        add_corpus_opts(p)
        p.set_defaults(func=func)
    p = g.add_parser("next", help="plan 0006: the one command to run next (the dispatcher's whole loop)")
    p.add_argument("--closing", action="store_true",
                   help="the open round's purpose is answered: dispose its leads and close it instead of asking again")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_flow_next)
