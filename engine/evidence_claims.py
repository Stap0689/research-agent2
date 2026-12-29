#!/usr/bin/env python3
"""evidence_claims.py -- registry subcommands of evidence.py (plan 0002 Phase B2).

  init          (--notebook NB | --corpus DIR)                         create the registry, pinned to the corpus
  status        ... [--json]                                           pin, drift, chain, item counts (exit 4 on drift)
  verify-chain  ... [--json]                                           event chain + item hash integrity (exit 4 on problems)
  source set-role  SID evidence|subject|excluded ...                   re-pins the registry
  source set-group SID GROUP ...                                       independence group for finding tiers
  claim add     --kind K [--text T] --sid S --find F [--find F2 --gap CLASS] [--occurrence K] [--ask A]
                [--sentences 2,3-5] [--round N] [--phase P] [--value V] [--attributed-to NAME]
                [--needle N --mode case|nocase] [--premise ID] [--successor-of ID] [--note TXT] [--allow-fuzzy]
                [--lint-accept CHECK] [--searched S<n>]
  claim import  --file stage.json [--partial] [--json]                 a staging file of claim specs; inputs only
  claim draft   A<n> [--out FILE] [--force]                            a staging file from the ask's references (C1)
  claim grade   ID GRADE [--note TXT] [--searched S<n>]

Every claim is linted at import (evidence_lint, plan 0003 C2): scope words the span does not carry, a span covering
too little of the text, an inference sharing no word with its premises, a note that claims an absence with no logged
full-corpus search (`evidence.py search` logs S<n>; `--searched S<n>` cites it). A refusal names the check; the spec's
`lint_accept: [check]` (or `--lint-accept`) overrides it, recorded on the claim and shown on its witness card.
  claim absent  ID [--needle N]... [--name-word W]...                  full-corpus absence record (uncapped hits)
  claim dispose-hit ID --hit KEY --disposition D [--note TXT]
  claim count   ID --needle N [--mode case|nocase] [--sid S]
  claim split   ID --file parts.json [--reason TXT]
  claim retire  ID --reason TXT [--note TXT]
  claim affirm  ID [--note TXT]                                        clear a premise_moved flag (plan 0003 D2)
  claim repremise ID --from C --to C                                   swap a premise for its successor (re-hashes)
  claim show    ID [--json]
  claim note    ID --text TXT [--searched S<n>]
  finding add   --text T --kind FINDING|INFERENCE|ABSENCE [--support C]... [--against C]... [--load-bearing] [--cap TXT]
                [--successor-of F]
  finding link  F [--support C]... [--against C]...
  finding retire F --reason TXT [--successor F2] [--note TXT]          a FAILed or superseded finding (plan 0004 A3)
  finding edit  F --text T [--cap TXT] [--load-bearing yes|no] [--kind K] [--reason TXT]   retire + successor, one write
  lead add      --text T [--round N] [--successor-of L]
  lead dispose  L --disposition D [--to-round N] [--ask A] [--cap TXT] [--claim C] [--reason TXT] [--searched S<n>]
                (--cap and --reason are accepted with any disposition and enter the hash, plan 0003 A12; --round is
                the older spelling of --to-round)
  lead retire   L --reason TXT [--note TXT] [--successor L2]           a lead whose text a witness FAILed (A12)

Every mutating verb takes --unlock: a locked item (a witness PASSed exactly this content) refuses
without it; with it the unlock is recorded first and the item re-enters the next manifest's scope.
While an escalation is open every mutation refuses (plan 0002 Phase C).

Exit codes: 0 ok; 1 usage; 3 refused (no registry, drifted corpus, broken chain, rule violation);
4 an import with failed rows (nothing written unless --partial), a drifted status, a broken chain;
5 a --find with no span.
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path
from typing import ContextManager, Dict, List, Optional, Tuple

import evidence_draft as dr
import evidence_flow_state as fs
import evidence_gate as gate
import evidence_prepare as pr
import evidence_schema as sc
import evidence_store as st
import witness_state as ws
from evidence_corpus import (GROUP_RE, ROLES, Corpus, SpanError, add_corpus_opts, corpus_root, dump_lock_path,
                             load_corpus, manifest_path, segment_label, validate_manifest)
from evidence_io import (EXIT_HITS, EXIT_OK, Refused, Usage, atomic_write_json, emit_json, guard_out_path, locked,
                         printable, read_json)

SUBJECT_TITLE_RE = re.compile(r"subject doc|not evidence", re.IGNORECASE)

# --------------------------------------------------------------------------- helpers


def _writing(root: Path) -> ContextManager[st.Registry]:
    """A claim, finding, lead or source write through the gate's one write path (T-0003-c-R1): a registry that runs
    a schema-2 flow (it has rounds) is preflighted before the write and its gate re-projected under the lock, so the
    hooks never read a stale `registry_head` (T-0002-c-R5); a scratch or pre-flow registry is written as is."""
    return gate.transaction(root, scratch_ok=True)


def _load(args: argparse.Namespace) -> Tuple[Path, Corpus]:
    root = corpus_root(args)
    return root, load_corpus(root)


def _spec_from_args(args: argparse.Namespace) -> dict:
    gaps = [{"class": g} for g in (args.gap or [])]
    return {
        "kind": args.kind, "text": args.text, "sid": args.sid, "find": args.find or [],
        "occurrence": args.occurrence if args.occurrence else None, "allow_fuzzy": args.allow_fuzzy,
        "ask": args.ask, "sentences": args.sentences, "round": args.round, "phase": args.phase, "gaps": gaps,
        "premises": args.premise or [], "value": args.value, "attributed_to": args.attributed_to,
        "needle": args.needle, "mode": args.mode, "successor_of": args.successor_of, "notes": args.note or [],
        "lint_accept": args.lint_accept or [], "searched": args.searched or [],
    }


def merge_spec(defaults: dict, spec: object, inherited: Optional[dict] = None) -> object:
    """Staging-file defaults under the row's own fields, then inherited fields (a split's original)
    for anything still unset. Non-dict rows pass through for prepare_claim to refuse. Shared with the ASK worker's
    CLAIMS apply (plan 0006 B1: a worker row is laid over its frozen stage spec exactly as a staging row is)."""
    if not isinstance(spec, dict):
        return spec
    merged = dict(defaults, **spec)
    for k, v in (inherited or {}).items():
        merged.setdefault(k, v)
    if merged.get("kind") == str(sc.ClaimKind.ABSENCE) and not merged.get("sentences") and "ask" not in spec:
        merged.pop("ask", None)        # T-0002-g-29a: a lead-backing absence claim with no sentence has no ask origin
    return merged


def _claim_line(c: dict) -> str:
    segs = " | ".join(f"{s['sid'][:8]} {s['tier']} {s['start']}-{s['end']}" for s in c.get("segments", []))
    return printable(f"{c['id']} {c['kind']} {c['grade']} hash {c['hash'][:12]}"
                     + (f" sid {c['attributed_sid'][:8]}" if c.get("attributed_sid") else "")
                     + (f" [{segs}]" if segs else "") + f"\n  text: {c['text'][:200]!r}")


def _print_claim(c: dict) -> None:
    print(_claim_line(c))
    for s in c.get("segments", []):
        print(printable(f"  segment {s['sid'][:8]} {segment_label(s)} raw {s['start']}-{s['end']} occurrence "
                        f"{s['occurrence']}/{s['of']} find {s['find']!r}\n    quote: {s['quote']!r}"))
    for g in c.get("gaps", []):
        print(f"  gap: {g['class']}{(' ' + g['note']) if g.get('note') else ''}")
    for key in ("numeric", "attribution", "count"):
        if c.get(key):
            print(f"  {key}: {c[key]}")
    a = c.get("absence")
    if a:
        print(f"  absence: result {a['result']} testability {a['testability']} needles {len(a['needles'])} "
              f"hits {a['totals']['hits']} in {a['totals']['sources']} sources over {a['sources_searched']} sources "
              f"(subject excluded: {len(a['subject_sids'])}, excluded: {len(a['excluded_sids'])})")
        for h in a["hits"]:
            d = a.get("dispositions", {}).get(h["key"])
            print(printable(f"    hit {h['key']} {h['sid'][:8]} {h['tier']} {h['needle_kind']} {h['start']}-{h['end']} "
                            f"{h['text']!r} -> {d['disposition'] if d else 'UNDISPOSED'}"))
    if c.get("premises"):
        print(f"  premises: {c['premises']}")
    for pid, mv in sorted((c.get("premise_moved") or {}).items()):
        print(f"  PREMISE MOVED: {pid} {mv.get('from')} -> {mv.get('to')} at {mv.get('at')} (affirm or regrade)")
    if c.get("lineage", {}).get("predecessors"):
        print(f"  successor of: {c['lineage']['predecessors']}")
    if c.get("retired"):
        print(f"  RETIRED: {c['retired']}")
    for n in c.get("notes", []):
        print(printable(f"  note: {n['text']}"))


def _role_tally(corpus: Corpus) -> dict:
    out = dict.fromkeys(ROLES, 0)
    for sid in corpus.by_sid:
        out[corpus.role(sid)] += 1
    return out


# --------------------------------------------------------------------------- init / status / chain


def _baseline_history(root: Path, corpus: object) -> Optional[dict]:
    """The server history to baseline a CANONICAL registry with (a scratch or test tree is never baselined):
    taken at init, so an out-of-band turn before the first round is reported, never absorbed (pyreview E)."""
    import evidence_gate as gate  # noqa: PLC0415
    import witness_state as ws  # noqa: PLC0415
    nb = (getattr(corpus, "manifest", None) or {}).get("notebook")
    if not ws.valid_notebook(nb) or gate.canonical_root(nb).resolve() != root.resolve():
        return None
    import evidence_reconcile as rcn  # noqa: PLC0415
    return rcn.fetch_history(str(nb))


def cmd_init(args: argparse.Namespace) -> int:
    """Create the registry beside a valid corpus and pin it; exit 3 if one exists. `--witness-model` pins the model
    every witness of the run is spawned on (plan 0005 A5): set here once, since init is the one write outside the gate
    and a registry is never re-initialized, so the pin is part of the run's identity and never changes. `--alarm-*`
    seeds the BUDGET_ALARM thresholds the same way (plan 0006 D6): the usage checks come before the corpus is read."""
    pin = getattr(args, "witness_model", None)
    if pin is not None and pin not in fs.WITNESS_MODEL_ALIASES:
        raise Usage(f"--witness-model {pin!r} is not a model the Agent tool's `model` field accepts "
                    f"({', '.join(fs.WITNESS_MODEL_ALIASES)}); the id a witness ran on is observed, never pinned")
    seeds = _alarm_seeds(args)
    root, corpus = _load(args)
    history = _baseline_history(root, corpus)
    with locked(root / st.LOCK_NAME):
        reg = st.Registry.create(root, corpus)
        if history is not None:
            import evidence_reconcile as rcn  # noqa: PLC0415 -- the reconcile stack only for a canonical registry
            rcn.record_baseline(reg, history)
        if pin is not None:
            reg.flow["witness_model"] = pin
            reg.flow_event("witness-model-pin", model=pin)
        if seeds:
            reg.flow.setdefault("alarms", {})["defaults"] = seeds
            reg.flow_event("alarm-seed", **seeds)
        reg.save()
    print(f"registry created: {st.registry_path(root)} pinned to {corpus.label} manifest {corpus.manifest_sha256[:12]}; "
          f"{len(corpus.by_sid)} sources, roles {_role_tally(corpus)}")
    print(f"witness model: {f'pin {pin} (every witness spawn carries `model: {pin}`)' if pin else 'inherit (no pin)'}")
    print("alarm thresholds: " + (", ".join(f"{k} {v:,}" for k, v in seeds.items()) + " (seeded at init; a BUDGET_ALARM "
                                  "prompts, never refuses)" if seeds else "the defaults in evidence_flow_state"))
    hints = _subject_hints(root)
    for row in hints:
        print(printable(f"  CHECK ROLE {row['sid'][:8]} is `evidence` but its title reads as a subject doc: "
                        f"{str(row.get('title'))[:120]!r}. If it is one, run `evidence.py source set-role "
                        f"{row['sid'][:8]} subject --notebook <ID>` before the first round (T-0002-f-13)"))
    if not hints:                             # plan 0005 B6 (G3 protocol line P8): silence read as a missing step
        print("  no subject-doc candidates: every source keeps role `evidence` unless you set one with `source set-role`")
    return EXIT_OK


ALARM_SEED_FLAGS = {"alarm_tokens_phase": "tokens", "alarm_runs_phase": "runs", "alarm_tokens_run": "tokens:run"}


def _alarm_seeds(args: argparse.Namespace) -> Dict[str, int]:
    """The BUDGET_ALARM thresholds `init --alarm-*` seeds (plan 0006 D6): per-phase tokens and runs (every phase key
    `tokens:P` / `runs:P` until a `continue` moves one) and the run total. Workers multiply subagent tokens by design
    (R8), so the seeds come from the measured brief sizes; a seed is a positive integer."""
    seeds: Dict[str, int] = {}
    for flag, key in ALARM_SEED_FLAGS.items():
        value = getattr(args, flag, None)
        if value is None:
            continue
        if value <= 0:
            raise Usage(f"--{flag.replace('_', '-')} takes a positive integer; got {value}")
        seeds[key] = int(value)
    return seeds


def _subject_hints(root: Path) -> List[dict]:
    """Evidence-role sources whose title marks them as the subject under study, not evidence (a hint only)."""
    manifest, _ = validate_manifest(root)
    return [r for r in manifest["sources"]
            if r.get("role") == "evidence" and SUBJECT_TITLE_RE.search(str(r.get("title") or ""))]


def cmd_status(args: argparse.Namespace) -> int:
    """Pin, drift, chain and item counts; exit 4 when the corpus has drifted from the pin."""
    root, corpus = _load(args)
    with st.open_registry(root, write=False) as reg:
        drift = reg.corpus_drift(corpus)
        active = reg.active_claims()
        out = {
            "registry": str(st.registry_path(root)), "stamp": reg.stamp(), "corpus_pin": {
                k: v for k, v in reg.corpus_pin.items() if k not in ("roles", "groups")},
            "roles": _role_tally(corpus), "corpus_drift": drift,
            "claims": {"active": len(active), "retired": len(reg.claims) - len(active),
                       "pending": sum(1 for c in active.values() if c["grade"] == sc.Grade.PENDING)},
            "findings": len(reg.findings), "leads": len(reg.leads), "chain_ok": not reg.verify_chain(),
        }
    if args.json:
        emit_json(out)
    else:
        s = out["stamp"]
        print(f"registry {out['registry']}\n  head {str(s['head'])[:12]} items {s['items_sha'][:12]} events {s['events']}")
        print(f"  corpus pin v{s['corpus_version']} stable {str(s['corpus_stable_sha'])[:12]}; roles {out['roles']}; "
              f"drift: {drift or 'none'}")
        print(f"  claims active {out['claims']['active']} (pending {out['claims']['pending']}) retired "
              f"{out['claims']['retired']}; findings {out['findings']}; leads {out['leads']}; chain {'OK' if out['chain_ok'] else 'BROKEN'}")
    return EXIT_OK if not drift else EXIT_HITS


def cmd_verify_chain(args: argparse.Namespace) -> int:
    """List every integrity problem (read-only, loads without refusing); exit 4 if there are any."""
    root = corpus_root(args)
    data = read_json(st.registry_path(root), "registry")
    if not isinstance(data, dict):
        raise Refused("registry is not an object")
    reg = st.Registry(root, data)
    problems = reg.verify_integrity()
    if args.json:
        emit_json({"ok": not problems, "problems": problems, "events": len(data.get("events", [])),
                   "head": data.get("head")})
    else:
        print(f"chain: {len(data.get('events', []))} events, head {str(data.get('head'))[:12]}: "
              + ("OK" if not problems else f"{len(problems)} problem(s)"))
        for p in problems:
            print(f"  {p}")
    return EXIT_OK if not problems else EXIT_HITS


# --------------------------------------------------------------------------- source roles / groups


def _edit_manifest(args: argparse.Namespace, field: str, value: Optional[str]) -> int:
    """Change one source's role or group in the manifest and re-pin the registry in one locked step
    (dump lock, then registry lock). The pin event binds the new role map into the chain."""
    root, corpus = _load(args)
    sid = corpus.resolve_sid(args.sid)
    with locked(dump_lock_path(root)), _writing(root) as reg:
        reg.check_corpus(corpus)
        manifest, _ = validate_manifest(root)
        row = next(s for s in manifest["sources"] if s["sid"] == sid)
        old = row.get(field)
        if old == value:
            print(f"{sid[:8]} {field} already {value!r}; nothing changed")
            return EXIT_OK
        tiers_before = reg.finding_tiers()
        row[field] = value
        atomic_write_json(manifest_path(root), manifest)
        corpus2 = load_corpus(root)
        reg.pin_corpus(corpus2)
        reg.pin_event(f"source-set-{field}", sid=sid, old=old, new=value)
        # A re-grouping can move a locked finding's computed tier (the witness judged that tier): unlock it.
        moved = [fid for fid, tier in reg.finding_tiers().items() if tier != tiers_before.get(fid)]
        for fid in moved:
            f = reg.findings[fid]
            if f.get("lock"):
                reg.set_lock(f, None, f"source-set-{field}: tier {tiers_before.get(fid)} -> "
                             f"{reg.finding_tiers()[fid]}")
    print(f"{sid[:8]} {field} {old!r} -> {value!r}; registry re-pinned to manifest {corpus2.manifest_sha256[:12]}; "
          f"roles {_role_tally(corpus2)}" + (f"; finding tier moved, unlocked: {moved}" if moved else ""))
    return EXIT_OK


def cmd_set_role(args: argparse.Namespace) -> int:
    """Set a source's role (evidence, subject, excluded); subject and excluded leave the absence scope."""
    if args.role not in ROLES:
        raise Usage(f"role must be one of {ROLES}")
    return _edit_manifest(args, "role", args.role)


def cmd_set_group(args: argparse.Namespace) -> int:
    """Set (or clear with -) a source's independence group; finding tiers count groups, not sources."""
    group = None if args.group in ("", "-", "none") else args.group
    if group is not None and not GROUP_RE.fullmatch(group):
        raise Usage("group must be 1-64 chars of letters, digits, . _ -")
    return _edit_manifest(args, "group", group)


# --------------------------------------------------------------------------- claims


def cmd_claim_add(args: argparse.Namespace) -> int:
    """One claim from the command line; every quote is extracted from a located span (exit 4/5 on span problems)."""
    root, corpus = _load(args)
    with _writing(root) as reg:
        reg.check_corpus(corpus)
        prepared = pr.prepare_claim(reg, corpus, _spec_from_args(args))
        claim = reg.add_claim(prepared)
    if args.json:
        emit_json(claim)
    else:
        _print_claim(claim)
    return EXIT_OK


def read_specs(path: Path) -> Tuple[dict, List[object]]:
    """A staging file: either a list of claim specs or {ask, round, phase, sid, claims:[...]} whose
    top-level fields default into every spec."""
    data = read_json(path, "staging file")
    if isinstance(data, list):
        return {}, data
    if isinstance(data, dict) and isinstance(data.get("claims"), list):
        defaults = {k: data[k] for k in ("ask", "round", "phase", "sid") if k in data}
        return defaults, data["claims"]
    raise Usage(f"{path} must be a list of claim specs or an object with a claims list")


def _prepare_rows(reg: st.Registry, corpus: Corpus, defaults: dict, specs: List[object]) -> Tuple[List[dict], List[dict]]:
    """Every staging row prepared (pure: nothing is written): (prepared claims, failure rows naming the error)."""
    prepared, failures = [], []
    for i, spec in enumerate(specs, 1):
        merged = merge_spec(defaults, spec)
        try:
            prepared.append(pr.prepare_claim(reg, corpus, merged))
        except (Usage, Refused, SpanError) as exc:
            failures.append({"row": i, "error": type(exc).__name__, "message": str(exc),
                             "spec": {k: merged.get(k) for k in ("kind", "sid", "find", "text")}
                             if isinstance(merged, dict) else merged})
    return prepared, failures


def cmd_claim_import(args: argparse.Namespace) -> int:
    """Import a staging file. Every row is prepared first (pure); all rows commit or none do (exit 4
    with the failures listed), unless --partial commits the rows that prepared."""
    root, corpus = _load(args)
    defaults, specs = read_specs(Path(args.file).expanduser())
    if not specs:
        raise Usage("the staging file holds no claim specs")
    with _writing(root) as reg:                     # T-0002-f-12: the gate never lags an import
        reg.check_corpus(corpus)
        prepared, failures = _prepare_rows(reg, corpus, defaults, specs)
        committed: List[dict] = []
        if not failures or args.partial:
            committed = [reg.add_claim(p) for p in prepared]
        if not committed:
            reg.discard()
    summary = _import_summary(committed, failures, len(specs))
    summary["written"] = bool(committed)
    if args.json:
        emit_json(summary)
    else:
        _print_import(summary, committed)
        if failures and not args.partial:
            print("NOTHING WRITTEN: fix the failed rows (or pass --partial to commit the rows that prepared)")
    return EXIT_OK if not failures else EXIT_HITS


def _import_summary(committed: List[dict], failures: List[dict], total: int) -> dict:
    segments = [s for c in committed for s in c.get("segments", [])]
    return {"rows": total, "committed": len(committed), "failed": len(failures), "failures": failures,
            "ids": [c["id"] for c in committed], "segments": len(segments),
            "segment_tiers": dict(Counter(s["tier"] for s in segments)),
            "claims_by_weakest_tier": _by_weakest_tier(committed),
            "case_exact_segments": sum(1 for s in segments if s.get("case_exact"))}


def _by_weakest_tier(claims: List[dict]) -> dict:
    """Claims tallied by their weakest segment tier (see evidence_store.weakest_tier)."""
    out = {"EXACT": 0, "NORMALIZED": 0, "FUZZY": 0, "none": 0}
    for c in claims:
        out[sc.weakest_tier(c) or "none"] += 1
    return out


def _print_import(summary: dict, committed: List[dict]) -> None:
    for c in committed:
        print(_claim_line(c))
        for check, detail in sorted((c.get("lint_accept") or {}).items()):
            print(printable(f"  lint overridden ({check}): {detail}"))
        for n in c.get("notes", []):
            if str(n.get("text", "")).startswith("lint:"):
                print(printable(f"  {n['text']}"))
    print(f"import: {summary['rows']} rows, {summary['committed']} committed, {summary['failed']} failed; "
          f"segments {summary['segments']} by tier {summary['segment_tiers']}; claims by weakest tier "
          f"{summary['claims_by_weakest_tier']}")
    for f in summary["failures"]:
        print(printable(f"  FAILED row {f['row']} {f['error']}: {f['message']}"))


def cmd_claim_grade(args: argparse.Namespace) -> int:
    """Grade a claim under the closed vocabulary and the kind/absence rules (exit 3 on a rule)."""
    root, corpus = _load(args)
    grade = sc.parse_enum(sc.Grade, args.grade, "grade")
    with _writing(root) as reg:
        reg.check_corpus(corpus)
        c = reg.grade_claim(args.id, grade, args.note, args.unlock, args.searched)
    print(_claim_line(c))
    return EXIT_OK


def cmd_claim_absent(args: argparse.Namespace) -> int:
    """Run and store the full-corpus absence record for an ABSENCE claim; exit 4 unless the result is ABSENT."""
    root, corpus = _load(args)
    with _writing(root) as reg:
        c = reg.get_claim(args.id)
        record = pr.run_absence(reg, corpus, c["text"], args.needle or [], args.name_word or [])
        c = reg.set_absence(args.id, record, args.unlock)
    if args.json:
        emit_json(c)
    else:
        _print_claim(c)
    return EXIT_OK if record["result"] == sc.AbsenceResult.ABSENT else EXIT_HITS


def cmd_claim_dispose_hit(args: argparse.Namespace) -> int:
    """Dispose one absence hit by its key; OTHER needs --note."""
    root, corpus = _load(args)
    disposition = sc.parse_enum(sc.HitDisposition, args.disposition, "disposition")
    with _writing(root) as reg:
        reg.check_corpus(corpus)
        c = reg.dispose_hit(args.id, args.hit, disposition, args.note, args.unlock)
    print(f"{c['id']} hit {args.hit} -> {disposition}; absence result now {c['absence']['result']}; grade {c['grade']}")
    return EXIT_OK


def cmd_claim_count(args: argparse.Namespace) -> int:
    """Recount a COUNT claim's needle per source (case or nocase) and store the result."""
    root, corpus = _load(args)
    mode = sc.parse_enum(sc.CountMode, args.mode, "mode")
    with _writing(root) as reg:
        sid = corpus.resolve_sid(args.sid) if args.sid else None
        record = pr.run_count(reg, corpus, args.needle, mode, sid)
        c = reg.set_count(args.id, record, args.unlock)
    print(f"{c['id']} count {record['needle']!r} ({record['mode']}, scope {record['scope'][:8]}): total {record['total']} "
          f"(whole-word {record['whole_word_total']}) in {record['sources_with_hits']} of {record['sources_searched']} sources")
    for s, n in sorted(record["per_sid"].items(), key=lambda kv: -kv[1]):
        print(f"  {s[:8]} {n}")
    return EXIT_OK


def cmd_claim_split(args: argparse.Namespace) -> int:
    """Retire a claim as SPLIT and add its successors from a parts file; they inherit origin, round
    and source unless the part says otherwise, and record the lineage."""
    root, corpus = _load(args)
    defaults, specs = read_specs(Path(args.file).expanduser())
    if len(specs) < 2:
        raise Usage("a split needs at least two part specs")
    with _writing(root) as reg:
        reg.check_corpus(corpus)
        original = reg.get_claim(args.id)
        origin = original.get("origin") or {}
        inherited = {"ask": origin.get("ask"), "phase": origin.get("phase"), "round": original.get("round"),
                     "sid": original.get("attributed_sid")}
        prepared = []
        for spec in specs:
            merged = merge_spec(defaults, spec, inherited)
            if isinstance(merged, dict):
                merged["successor_of"] = args.id
            prepared.append(pr.prepare_claim(reg, corpus, merged))
        successors = [reg.add_claim(p) for p in prepared]
        reg.retire_claim(args.id, "SPLIT", args.reason, [s["id"] for s in successors], args.unlock)
    print(f"{args.id} retired (SPLIT) -> {[s['id'] for s in successors]}")
    for s in successors:
        print(_claim_line(s))
    return EXIT_OK


def cmd_claim_retire(args: argparse.Namespace) -> int:
    """Retire a claim (immutable afterwards; it leaves finding tiers and verify-doc)."""
    root, corpus = _load(args)
    with _writing(root) as reg:
        reg.check_corpus(corpus)
        c = reg.retire_claim(args.id, args.reason, args.note, unlock=args.unlock)
    print(f"{c['id']} retired: {args.reason}")
    return EXIT_OK


def cmd_claim_affirm(args: argparse.Namespace) -> int:
    """Clear a dependent's premise_moved flag: the actor re-read the inference against the premise's new grade."""
    root = corpus_root(args)
    with _writing(root) as reg:
        c = reg.affirm_claim(args.id, args.note)
    print(f"{c['id']} affirmed: premise_moved cleared (hash {c['hash'][:12]} unchanged, "
          f"lock {'kept' if c.get('lock') else 'none'})")
    return EXIT_OK


def cmd_claim_repremise(args: argparse.Namespace) -> int:
    """Swap one premise of an INFERENCE/SYNTHESIS claim for another active claim (a retired premise's successor)."""
    root = corpus_root(args)
    with _writing(root) as reg:
        c = reg.repremise_claim(args.id, args.from_id, args.to_id, args.unlock)
    print(f"{c['id']} premises now {c['premises']} (grade {c['grade']}, hash {c['hash'][:12]}); it re-enters the next scope")
    return EXIT_OK


def cmd_claim_show(args: argparse.Namespace) -> int:
    """Print one claim (active or retired) with its segments, absence hits and keys."""
    root = corpus_root(args)
    with st.open_registry(root, write=False) as reg:
        c = reg.get_claim(args.id, active=False)
    if args.json:
        emit_json(c)
    else:
        _print_claim(c)
    return EXIT_OK


def cmd_claim_draft(args: argparse.Namespace) -> int:
    """Draft a staging file from an ask's NotebookLM references (plan 0003 C1): one spec per cited sentence and source,
    find phrases that locate, UNLOCATED entries for the rest. Writes the file; grades and imports nothing."""
    root, corpus = _load(args)
    out = guard_out_path(args.out or Path.cwd() / f"stage-{args.ask}.json",
                         [(root, "notebook evidence dir"), (ws.anchor_dir(), "anchor dir"), (ws.state_dir(), "witness-state dir")])
    if out.exists() and not args.force:
        raise Refused(f"{out} exists; pass --out PATH or --force to overwrite it")
    with st.open_registry(root, write=False) as reg:
        reg.check_corpus(corpus)
        doc = dr.draft(reg, corpus, args.ask)
    atomic_write_json(out, doc)
    if args.json:
        emit_json(dict(doc, path=str(out)))
    else:
        print(printable(dr.render_draft_summary(doc, str(out))))
    return EXIT_OK


def cmd_claim_note(args: argparse.Namespace) -> int:
    """Attach a note (outside the hash; never rendered into the evidence set or the deliverable). A note that claims an
    absence needs --searched S<n> naming a logged full-corpus search (plan 0003 C3)."""
    root = corpus_root(args)
    with _writing(root) as reg:
        reg.add_note(args.id, args.text, args.searched)
    print(f"{args.id} note recorded (notes never enter the hash or the deliverable)"
          + (f"; backed by search {args.searched}" if args.searched else ""))
    return EXIT_OK


# --------------------------------------------------------------------------- findings / leads


def cmd_finding_add(args: argparse.Namespace) -> int:
    """Add a finding over existing claims and print its computed tier."""
    root = corpus_root(args)
    kind = sc.parse_enum(sc.FindingKind, args.kind, "kind")
    with _writing(root) as reg:
        f = reg.add_finding(args.text, kind, args.support or [], args.against or [], args.load_bearing, args.cap,
                            successor_of=args.successor_of)
        tier, detail = reg.finding_tier(f)
    print(f"{f['id']} {f['kind']} tier {tier} (groups {detail['groups']}, supported {detail['supported']}, "
          f"pending {detail['pending']}) hash {f['hash'][:12]}; phase {f.get('phase')}"
          + (f"; successor of {args.successor_of}" if args.successor_of else "") + f"\n  text: {f['text'][:200]!r}")
    print(_finding_next(f))
    return EXIT_OK


def cmd_finding_retire(args: argparse.Namespace) -> int:
    """Retire a finding (plan 0004 A3, d-7), optionally for a successor finding: immutable afterwards, out of the point
    of use and every scope; a FAIL on it settles once the successor locks."""
    root = corpus_root(args)
    with _writing(root) as reg:
        f = reg.retire_finding(args.id, args.reason, note=args.note, successor=args.successor, unlock=args.unlock)
    settles = ("a FAIL on it settles once its successor is locked" if args.successor
               else "a FAIL on it settles at the next settle pass (it has no successor)")
    print(f"{f['id']} retired: {args.reason}" + (f"; successor {args.successor}" if args.successor else "")
          + f"\n  it leaves the point of use; {settles}")
    return EXIT_OK


def cmd_finding_edit(args: argparse.Namespace) -> int:
    """`finding edit F --text T`: retire F and add its successor with the new text (and cap, load-bearing flag, kind)
    over the same supports and againsts, in one write (plan 0004 A3: the one-line wording fix G2 needed two prompts for)."""
    root = corpus_root(args)
    with _writing(root) as reg:
        old = reg.get_active_finding(args.id)
        kind = sc.parse_enum(sc.FindingKind, args.kind, "kind") if args.kind else sc.FindingKind(old["kind"])
        load_bearing = old.get("load_bearing") if args.load_bearing is None else args.load_bearing == "yes"
        cap = old.get("cap") if args.cap is None else (args.cap or None)
        reg.retire_finding(args.id, args.reason or "EDITED", note=args.note, unlock=args.unlock)
        new = reg.add_finding(args.text, kind, list(old.get("supports") or []), list(old.get("against") or []),
                              bool(load_bearing), cap, successor_of=args.id)
        tier, _ = reg.finding_tier(new)
    print(f"{args.id} retired ({args.reason or 'EDITED'}) -> {new['id']} {new['kind']} tier {tier} hash {new['hash'][:12]}"
          f"\n  text: {new['text'][:200]!r}")
    print(_finding_next(new))
    return EXIT_OK


def _finding_next(f: dict) -> str:
    """The witness a finding needs (plan 0003 B3): printed whenever a finding is added or linked."""
    return (f"  next: `manifest build --finding {f['id']}` once no round or remediation is open (the finding with its "
            "unlocked supports, againsts and their premises; the deliverable may cite it only when locked)")


def cmd_finding_link(args: argparse.Namespace) -> int:
    """Link more supports/againsts to a finding and print its recomputed tier."""
    root = corpus_root(args)
    if not (args.support or args.against):
        raise Usage("pass --support and/or --against")
    with _writing(root) as reg:
        f = reg.link_finding(args.id, args.support or [], args.against or [], args.unlock)
        tier, detail = reg.finding_tier(f)
    print(f"{f['id']} supports {f['supports']} against {f['against']} tier {tier} (groups {detail['groups']})")
    print(_finding_next(f))
    return EXIT_OK


# The fields each disposition requires (the CLI's check, shared with the DISPOSE worker's apply, plan 0006 B3).
DISPOSITION_NEEDS = {
    sc.LeadDisposition.OPEN: (), sc.LeadDisposition.CHASED: ("round",), sc.LeadDisposition.BOUNDED: ("cap",),
    sc.LeadDisposition.BOUNDARY: ("claim",), sc.LeadDisposition.DEFERRED: ("round",),
    sc.LeadDisposition.OUT_OF_SCOPE: ("reason",),
}
DISPOSITION_OPTIONAL = ("cap", "reason")      # accepted with any disposition; both enter the lead hash (plan 0003 A12)


def cmd_lead_add(args: argparse.Namespace) -> int:
    """Add an OPEN lead, optionally as the successor of a retired or FAILED lead."""
    root = corpus_root(args)
    with _writing(root) as reg:
        ld = reg.add_lead(args.text, args.round, args.successor_of)
    print(f"{ld['id']} OPEN hash {ld['hash'][:12]}" + (f" successor of {args.successor_of}" if args.successor_of else "")
          + f"\n  text: {ld['text'][:200]!r}")
    return EXIT_OK


def cmd_lead_retire(args: argparse.Namespace) -> int:
    """Retire a lead whose text a witness FAILed (plan 0003 A12): immutable afterwards; its successor carries the lineage."""
    root = corpus_root(args)
    with _writing(root) as reg:
        ld = reg.retire_lead(args.id, args.reason, note=args.note, successor=args.successor, unlock=args.unlock)
    print(f"{ld['id']} retired: {args.reason}" + (f"; successor {args.successor}" if args.successor else ""))
    return EXIT_OK


def cmd_lead_dispose(args: argparse.Namespace) -> int:
    """Dispose a lead; each disposition requires its fields (CHASED round + exactly one of ask / claims, BOUNDED cap,
    BOUNDARY an ABSENCE claim, DEFERRED round, OUT-OF-SCOPE reason); --cap and --reason are kept with any disposition."""
    root = corpus_root(args)
    kind = sc.parse_enum(sc.LeadDisposition, args.disposition, "disposition")
    disposition = {"kind": str(kind)}
    for field in DISPOSITION_NEEDS[kind]:
        value = getattr(args, field, None)
        if value in (None, ""):
            raise Usage(f"disposition {kind} needs --{field}")
        disposition[field] = value
    if kind == sc.LeadDisposition.CHASED:        # plan 0005 B1: by the ask that chased it, or by a chase round's claims
        if args.ask:
            disposition["ask"] = args.ask
        if args.claims:
            disposition["claims"] = [c.strip() for c in args.claims.split(",") if c.strip()]
    for field in DISPOSITION_OPTIONAL:
        value = getattr(args, field, None)
        if value not in (None, "") and field not in disposition:
            disposition[field] = value
    with _writing(root) as reg:
        if kind == sc.LeadDisposition.BOUNDARY:
            c = reg.get_claim(args.claim)
            if c["kind"] != sc.ClaimKind.ABSENCE:
                raise Refused(f"BOUNDARY needs an ABSENCE claim; {args.claim} is {c['kind']}")
        ld = reg.dispose_lead(args.id, disposition, unlock=args.unlock, searched=args.searched)
        chased_ask = reg.asks.get(str(disposition.get("ask") or ""))
    print(f"{ld['id']} -> {ld['disposition']}")
    if ld["disposition"].get("lint"):
        print(printable(f"  note: {ld['disposition']['lint']}"))
    if chased_ask and (line := fs.truncation_line(chased_ask)):      # plan 0005 B5: the answer `ask` printed was cut
        print(line)
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def add_unlock_opt(p: argparse.ArgumentParser) -> None:
    p.add_argument("--unlock", action="store_true",
                   help="change a locked item (the unlock is recorded; it re-enters the next scope)")


def add_searched_opt(p: argparse.ArgumentParser) -> None:
    p.add_argument("--searched", action="append",
                   help="a logged search S<n> behind a note or reason that claims an absence (plan 0003 C3)")


def add_group(sub: argparse._SubParsersAction, name: str, help_text: str) -> argparse._SubParsersAction:
    """A nested verb group (`claim add`, `finding link`, ...). The group parser itself prints help and
    exits 1 when no verb is given, through the dispatcher's missing-func path."""
    p = sub.add_parser(name, help=help_text)
    inner = p.add_subparsers(dest=f"{name}_cmd", parser_class=type(p))
    p.set_defaults(parser=p)
    return inner


def _register_registry(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("init", help="create the evidence registry beside the corpus manifest")
    p.add_argument("--witness-model", help=f"pin the witness model for the run ({', '.join(fs.WITNESS_MODEL_ALIASES)}); "
                                           "absent: witnesses inherit")
    p.add_argument("--alarm-tokens-phase", type=int, metavar="N",
                   help=f"plan 0006 D6: BUDGET_ALARM subagent tokens per phase (default {fs.ALARM_TOKENS_PER_PHASE:,})")
    p.add_argument("--alarm-runs-phase", type=int, metavar="N",
                   help=f"plan 0006 D6: BUDGET_ALARM runs (witnesses and workers) per phase (default {fs.ALARM_RUNS_PER_PHASE})")
    p.add_argument("--alarm-tokens-run", type=int, metavar="N",
                   help=f"plan 0006 D6: BUDGET_ALARM subagent tokens for the whole run (default {fs.ALARM_TOKENS_RUN:,})")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("status", help="registry pin, drift, chain and item counts")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("verify-chain", help="verify the event hash chain and every item hash")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_verify_chain)


def _register_source(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("set-role")
    p.add_argument("sid")
    p.add_argument("role")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_set_role)
    p = g.add_parser("set-group")
    p.add_argument("sid")
    p.add_argument("group", help="group name, or - to clear")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_set_group)


def _register_claim(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("add")
    p.add_argument("--kind", required=True, help="|".join(k.value for k in sc.ClaimKind))
    p.add_argument("--text")
    p.add_argument("--sid")
    p.add_argument("--find", action="append")
    p.add_argument("--occurrence", type=int, action="append", help="one per --find; 0 means unique")
    p.add_argument("--gap", action="append", help="junction class between consecutive segments")
    p.add_argument("--ask")
    p.add_argument("--sentences")
    p.add_argument("--round", type=int)
    p.add_argument("--phase")
    p.add_argument("--value", help="NUMERIC: the number as it must appear in the quote")
    p.add_argument("--attributed-to", help="ATTRIBUTION: the name that must locate in the source")
    p.add_argument("--needle", help="COUNT: the needle to count")
    p.add_argument("--mode", default="nocase", help="COUNT: case|nocase")
    p.add_argument("--premise", action="append", help="INFERENCE/SYNTHESIS: a claim id this rests on")
    p.add_argument("--successor-of", help="the retired claim this one continues (lineage is kept)")
    p.add_argument("--note", action="append")
    add_searched_opt(p)
    p.add_argument("--lint-accept", action="append", help="override one lint check by name (recorded on the claim)")
    p.add_argument("--allow-fuzzy", action="store_true")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_add)
    p = g.add_parser("import")
    p.add_argument("--file", required=True)
    p.add_argument("--partial", action="store_true", help="commit the rows that prepared; default is all-or-nothing")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_import)
    p = g.add_parser("draft")
    p.add_argument("ask", help="the ask whose references to draft from (A<n>)")
    p.add_argument("--out", help="the staging file to write (default: ./stage-A<n>.json)")
    p.add_argument("--force", action="store_true", help="overwrite an existing file")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_draft)
    p = g.add_parser("grade")
    p.add_argument("id")
    p.add_argument("grade", help="|".join(gr.value for gr in sc.Grade))
    p.add_argument("--note")
    add_searched_opt(p)
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_grade)
    p = g.add_parser("absent")
    p.add_argument("id")
    p.add_argument("--needle", action="append", help="an extra actor needle (searched with its own windows)")
    p.add_argument("--name-word", action="append", help="a name that must be present for FABRICATED")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_absent)
    p = g.add_parser("dispose-hit")
    p.add_argument("id")
    p.add_argument("--hit", required=True)
    p.add_argument("--disposition", required=True, help="|".join(d.value for d in sc.HitDisposition))
    p.add_argument("--note")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_dispose_hit)
    p = g.add_parser("count")
    p.add_argument("id")
    p.add_argument("--needle", required=True)
    p.add_argument("--mode", default="nocase")
    p.add_argument("--sid")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_count)
    p = g.add_parser("split")
    p.add_argument("id")
    p.add_argument("--file", required=True, help="staging file of the successor specs")
    p.add_argument("--reason")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_split)
    p = g.add_parser("retire")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--note")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_retire)
    p = g.add_parser("affirm")
    p.add_argument("id")
    p.add_argument("--note")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_affirm)
    p = g.add_parser("repremise")
    p.add_argument("id")
    p.add_argument("--from", dest="from_id", required=True, help="the premise id to replace")
    p.add_argument("--to", dest="to_id", required=True, help="the active claim that takes its place")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_repremise)
    p = g.add_parser("show")
    p.add_argument("id")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_show)
    p = g.add_parser("note")
    p.add_argument("id")
    p.add_argument("--text", required=True)
    add_searched_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_claim_note)


def _register_finding(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("add")
    p.add_argument("--text", required=True)
    p.add_argument("--kind", default="FINDING", help="FINDING|INFERENCE|ABSENCE")
    p.add_argument("--support", action="append")
    p.add_argument("--against", action="append")
    p.add_argument("--load-bearing", action="store_true")
    p.add_argument("--cap", help="the cap sentence the deliverable must carry")
    p.add_argument("--successor-of", help="the retired or FAILED finding this one continues (lineage is kept)")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_finding_add)
    p = g.add_parser("retire")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--note")
    p.add_argument("--successor", help="the active finding that carries the corrected text")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_finding_retire)
    p = g.add_parser("edit")
    p.add_argument("id")
    p.add_argument("--text", required=True, help="the corrected finding text")
    p.add_argument("--kind", help="FINDING|INFERENCE|ABSENCE (default: unchanged)")
    p.add_argument("--cap", help="the new cap sentence (empty string clears it; default: unchanged)")
    p.add_argument("--load-bearing", choices=("yes", "no"), help="default: unchanged")
    p.add_argument("--reason", help="why the text changed (default EDITED)")
    p.add_argument("--note")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_finding_edit)
    p = g.add_parser("link")
    p.add_argument("id")
    p.add_argument("--support", action="append")
    p.add_argument("--against", action="append")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_finding_link)


def _register_lead(g: argparse._SubParsersAction) -> None:
    p = g.add_parser("add")
    p.add_argument("--text", required=True)
    p.add_argument("--round", type=int)
    p.add_argument("--successor-of", help="the retired or FAILED lead this one continues (lineage is kept)")
    add_corpus_opts(p)
    p.set_defaults(func=cmd_lead_add)
    p = g.add_parser("retire")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--note")
    p.add_argument("--successor", help="the lead that carries the corrected text (it records this lead as predecessor)")
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_lead_retire)
    p = g.add_parser("dispose")
    p.add_argument("id")
    p.add_argument("--disposition", required=True, help="|".join(d.value for d in sc.LeadDisposition))
    p.add_argument("--to-round", "--round", dest="round", type=int,
                   help="CHASED: the round it was chased in; DEFERRED: the round to chase it in (T-0002-g-29c)")
    p.add_argument("--ask", help="CHASED: the ask of that round that chased it (exactly one of --ask / --claims)")
    p.add_argument("--claims", help="CHASED: comma-separated active claims a chase round registered for it (plan 0005 B1)")
    p.add_argument("--cap")
    p.add_argument("--claim")
    p.add_argument("--reason")
    add_searched_opt(p)
    add_unlock_opt(p)
    add_corpus_opts(p)
    p.set_defaults(func=cmd_lead_dispose)


def register(sub: argparse._SubParsersAction) -> None:
    _register_registry(sub)
    _register_source(add_group(sub, "source", "set a source's role or independence group"))
    _register_claim(add_group(sub, "claim",
                              "claims: add, import, grade, absent, dispose-hit, count, split, retire, affirm, repremise, "
                              "show, note"))
    _register_finding(add_group(sub, "finding", "findings: add, link, retire, edit"))
    _register_lead(add_group(sub, "lead", "leads: add, retire, dispose"))
