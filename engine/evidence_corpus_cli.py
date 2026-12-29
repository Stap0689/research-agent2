#!/usr/bin/env python3
"""evidence_corpus_cli.py -- corpus subcommands of evidence.py (plan 0002 Phase A, split in Phase B).

  dump    --notebook NB [--refresh]                         fetch every source's fulltext, write manifest
  search  PHRASE (--notebook NB | --corpus DIR) [--sid S] [--role R] [--window N] [--context N] [--json]
          (beside a registry every search is logged as S<n>, plan 0003 C3; an absence note cites it with --searched)
  locate  --sid S --find PHRASE ... [--occurrence K] [--allow-fuzzy] [--json]
  locate  --batch FILE.jsonl ...                            one process, many locates (sid, find, occurrence)

Exit codes: 0 ok / located; 1 usage; 3 refused; 4 hits, ambiguous, partial, cannot grade absent, or
any batch row failed; 5 absent-gradable (search) / no span (locate).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import evidence_flow_state as fs
import evidence_gate as gate
import evidence_store as st
import evidence_text as et
import nblm
from evidence_corpus import (CORPUS_SUBDIR, MANIFEST_NAME, MAX_SOURCE_BYTES, Corpus, LazyDocs, SpanError,
                             add_corpus_opts, build_manifest, corpus_root, dump_lock_path, load_corpus, notebook_dir,
                             roles_arg, select_span, source_entry)
from evidence_io import (EXIT_ABSENT, EXIT_HITS, EXIT_OK, EXIT_REFUSED, Refused, Usage, atomic_write_json,
                         collapse_ws, emit_json, encode, fsync_dir, locked, printable, read_json, read_text)

ARCHIVING_GLOB = ".corpus-v*-archiving"

# --------------------------------------------------------------------------- dump


def _read_previous_manifest(nb_dir: Path, refresh: bool) -> Optional[dict]:
    manifest_path = nb_dir / MANIFEST_NAME
    corpus_dir = nb_dir / CORPUS_SUBDIR
    stuck = sorted(nb_dir.glob(ARCHIVING_GLOB)) if nb_dir.is_dir() else []
    if stuck:
        raise Refused(f"{stuck[0]} is an interrupted archive from a crashed --refresh; it holds the previous "
                      "corpus. Finish it by hand (rename to corpus-v<N>) before dumping again")
    if not manifest_path.exists():
        if corpus_dir.exists():
            raise Refused(f"{corpus_dir} exists without a manifest (an interrupted dump). Move it aside "
                          "by hand before dumping again")
        return None
    if not refresh:
        raise Refused(f"{manifest_path} exists; pass --refresh to fetch a new corpus version "
                      "(the current one is kept as corpus-v<N>)")
    previous = read_json(manifest_path, "previous manifest")
    if not isinstance(previous, dict) or not isinstance(previous.get("sources"), list):
        raise Refused("the previous manifest is malformed; repair or move it aside first")
    archive = nb_dir / f"corpus-v{int(previous.get('corpus_version', 0))}"
    if archive.exists():
        raise Refused(f"{archive} already exists; refusing to overwrite an archived corpus")
    return previous


def _fetch_entries(notebook: str, listed: List[dict], prev_by_sid: Dict[str, dict],
                   stage_corpus: Path) -> List[dict]:
    entries = []
    for i, src in enumerate(listed, 1):
        sid = src["id"]
        payload, err = nblm.fetch_fulltext(notebook, sid)
        entry = source_entry(sid, src, prev_by_sid.get(sid, {}), payload, err)
        if payload is not None and (entry.get("bytes") or 0) <= MAX_SOURCE_BYTES:
            (stage_corpus / f"{sid}.txt").write_bytes(encode(payload["content"]))
        entries.append(entry)
        progress = f"ERROR {entry['error']}" if entry.get("error") else f"{entry['bytes']} bytes"
        print(f"[{i}/{len(listed)}] {sid[:8]} {progress} | {printable(str(entry['title']))[:60]}", flush=True)
        time.sleep(nblm.FETCH_PAUSE)
    return entries


def _commit_stage(nb_dir: Path, stage: Path, previous: Optional[dict]) -> None:
    """Archive the previous corpus (if any) and move the staged one into place. The archive is
    assembled under a hidden name and renamed last, so a crash mid-swap leaves either the old
    corpus or a hidden partial archive, never a half-archived live corpus."""
    nb_dir.mkdir(parents=True, exist_ok=True)
    if previous is not None:
        version = int(previous.get("corpus_version", 0))
        hidden = nb_dir / f".corpus-v{version}-archiving"
        if hidden.exists():      # never deleted: it may be the only copy of the pinned corpus
            raise Refused(f"{hidden} exists (interrupted archive); finish it by hand before dumping again")
        hidden.mkdir()
        os.replace(nb_dir / CORPUS_SUBDIR, hidden / CORPUS_SUBDIR)
        os.replace(nb_dir / MANIFEST_NAME, hidden / MANIFEST_NAME)
        os.replace(hidden, nb_dir / f"corpus-v{version}")
    os.replace(stage / CORPUS_SUBDIR, nb_dir / CORPUS_SUBDIR)
    os.replace(stage / MANIFEST_NAME, nb_dir / MANIFEST_NAME)
    fsync_dir(nb_dir)


def cmd_dump(args: argparse.Namespace) -> int:
    """Fetch every source fulltext into a new corpus version. Exit 3 when any fetch failed (the
    manifest is written with complete=false, and search/locate refuse it)."""
    nb_dir = notebook_dir(args.notebook)
    _read_previous_manifest(nb_dir, args.refresh)       # fail fast (no network) on an existing corpus
    listed = nblm.fetch_source_list(args.notebook)      # validated before anything is written to disk
    cli = nblm.cli_record()
    nb_dir.parent.mkdir(parents=True, exist_ok=True)   # stage on the same filesystem so os.replace is atomic
    with locked(dump_lock_path(nb_dir)):
        previous = _read_previous_manifest(nb_dir, args.refresh)   # authoritative read, under the lock
        prev_by_sid = {s["sid"]: s for s in (previous or {}).get("sources", []) if isinstance(s, dict)}
        stage = Path(tempfile.mkdtemp(dir=str(nb_dir.parent), prefix=f".{args.notebook}-stage-"))
        try:
            (stage / CORPUS_SUBDIR).mkdir()
            entries = _fetch_entries(args.notebook, listed, prev_by_sid, stage / CORPUS_SUBDIR)
            manifest = build_manifest(args.notebook, entries, previous, cli)
            atomic_write_json(stage / MANIFEST_NAME, manifest)
            _commit_stage(nb_dir, stage, previous)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    errors = sum(1 for e in entries if e.get("error"))
    print(f"corpus v{manifest['corpus_version']}: {len(entries)} sources, {errors} fetch errors, "
          f"content_sha {manifest['content_sha'][:12]} -> {nb_dir / MANIFEST_NAME}")
    if errors:
        print("REFUSED: the corpus is incomplete; search and locate will refuse it until a clean --refresh.")
        return EXIT_REFUSED
    return EXIT_OK


# --------------------------------------------------------------------------- search


def print_hit(h: et.Hit, raw: str, context: int, prefix: str = "  ") -> None:
    before = collapse_ws(raw[max(0, h.start - context):h.start])
    after = collapse_ws(raw[h.end:h.end + context])
    print(printable(f"{prefix}{h.sid[:8]} {et.hit_label(h):<24} {h.start}-{h.end} | ...{before}"
                    f"[[{collapse_ws(raw[h.start:h.end])}]]{after}..."))


_VERDICT_EXIT = {"HITS": EXIT_HITS, "NOT_GRADABLE": EXIT_HITS, "SCOPED": EXIT_HITS, "ABSENT": EXIT_ABSENT}


def _print_search(corpus: Corpus, docs: LazyDocs, result: et.SearchResult, roles: Tuple[str, ...],
                  sid: Optional[str], context: int, verdict: str) -> None:
    totals = result.totals()
    chars = sum(len(corpus.raw(s)) for s in docs)
    print(f"corpus: {corpus.label}; searched {len(docs)} sources ({','.join(roles)}{' sid ' + sid[:8] if sid else ''}), "
          f"{chars} chars")
    print(f"phrase: {result.phrase!r}  testability {result.testability}  window {result.window}  "
          f"needles {len(result.needles)} (1 full + {len(result.needles) - 1} windows/halves)")
    print("=" * 78)
    for kind in (et.NeedleKind.FULL, et.NeedleKind.HALF, et.NeedleKind.WINDOW):
        hs = [h for h in result.hits if h.needle_kind == kind]
        if not hs:
            continue
        t = totals[kind]
        print(f"{kind}: {t['hits']} hits in {t['sources']} sources {dict(t['by_tier'])}")
        last_needle = None
        for h in hs:
            if kind != et.NeedleKind.FULL and h.needle != last_needle:
                print(f" needle {h.needle!r}")
                last_needle = h.needle
            print_hit(h, corpus.raw(h.sid), context)
    print("=" * 78)
    t = totals["all"]
    print(f"TOTAL: {t['hits']} hits in {t['sources']} sources {dict(t['by_tier'])}; FULL per source "
          f"{totals['full_per_source'] or '{}'}")
    print(verdict)


def run_search(corpus: Corpus, phrase: str, roles: Tuple[str, ...] = ("evidence",), sid: Optional[str] = None,
               window: int = et.DEFAULT_WINDOW) -> Tuple[LazyDocs, et.SearchResult, str, str, bool]:
    """Search + the absence policy, shared by the CLI and by `claim absent`. Returns
    (docs, result, grade code, verdict text, full_scope)."""
    docs = corpus.select(roles, sid)
    if not docs:
        raise Refused(f"no sources with role {','.join(roles)} in {corpus.label}; a search over zero sources "
                      "proves nothing")
    result = et.search(phrase, docs, window=window)
    full_scope = sid is None and "evidence" in roles
    code_name, verdict = et.grade_absence(result, full_scope)
    return docs, result, code_name, verdict, full_scope


def search_json(corpus: Corpus, docs: LazyDocs, result: et.SearchResult, roles: Tuple[str, ...], sid: Optional[str],
                window: int, full_scope: bool, code_name: str, verdict: str, context: int) -> dict:
    return {
        "corpus": dict(corpus.provenance(), sources_searched=len(docs), roles=list(roles), sid=sid,
                       window=window, full_scope=full_scope),
        "phrase": result.phrase, "testability": result.testability,
        "needles": [{"kind": n.kind, "text": n.text} for n in result.needles],
        "totals": result.totals(), "grade": code_name, "verdict": verdict, "exit": _VERDICT_EXIT[code_name],
        "hits": [h.as_dict(corpus.raw(h.sid), context) for h in result.hits],
    }


def log_search(root: Path, record: dict) -> Optional[dict]:
    """Plan 0003 C3: when a registry exists beside the corpus, the search is logged in its flow block as S<n> (an
    absence note or a lead disposition cites it with --searched), and the gate is re-projected under the registry lock
    so the hooks never read a stale head. A search is never refused for a logging problem: the problem is said on
    stderr and the result stands. A paused registry (an open escalation) still logs: a search is read-only on the
    evidence. A registry the integrity preflight refuses (rolled back, forged) is not written. This is the one registry
    write a witness subagent makes (the brief names `search` as its search tool); only the phrase is the witness's.
    Written through the gate's one write path (T-0003-c-R1): a flow registry is preflighted (a rolled-back or forged
    registry takes no event, not even a search's) and projected under the lock."""
    if not st.registry_path(root).is_file():
        return None
    logged: List[dict] = []              # carries the record past a ProjectionFailed, which drops transition's value
    try:
        gate.transition(root, lambda reg, _c: logged.append(reg.log_search(record)), paused_ok=True, scratch_ok=True)
    except gate.ProjectionFailed as exc:
        print(f"search logged as {logged[0]['id']} but {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 -- the log is best effort, said aloud; the search result stands
        if not isinstance(exc, (Refused, Usage, OSError)):
            traceback.print_exc()                # a bug, not a refusal: show it, then let the search stand
        print(f"search not logged: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    return logged[0]


def cmd_search(args: argparse.Namespace) -> int:
    """Every hit of a phrase and its sub-needles at every tier. Exit 4 on any hit, a non-gradable
    needle, or a partial scope; exit 5 only for a gradable absence over the full evidence corpus. With a registry
    beside the corpus the search is logged as S<n> (plan 0003 C3)."""
    root = corpus_root(args)
    corpus = load_corpus(root)
    sid = corpus.resolve_sid(args.sid) if args.sid else None
    roles = roles_arg(args.role)
    docs, result, code_name, verdict, full_scope = run_search(corpus, args.phrase, roles, sid, args.window)
    log = log_search(root, fs.search_record(args.phrase, sid, roles, result, full_scope))
    if args.json:
        out = search_json(corpus, docs, result, roles, sid, args.window, full_scope, code_name, verdict, args.context)
        out["log"] = log
        emit_json(out)
    else:
        _print_search(corpus, docs, result, roles, sid, args.context, verdict)
        if log:
            scope = "full corpus" if full_scope else "partial scope"
            print(f"logged as {log['id']} ({scope}); cite it with --searched {log['id']}")
    return _VERDICT_EXIT[code_name]


# --------------------------------------------------------------------------- locate


def _print_span_error(exc: SpanError, raw: str, context: int) -> None:
    print(str(exc))
    for k, h in enumerate(exc.hits, 1):
        print_hit(h, raw, context, prefix=f" #{k} ")


def _span_error_row(exc: SpanError, sid: str, find: str, raw: str, context: int) -> dict:
    return {"located": False, "sid": sid, "find": find, "error": type(exc).__name__, "message": str(exc),
            "tier": exc.tier, "exit": exc.exit_code, "hits": [h.as_dict(raw, context) for h in exc.hits]}


def _locate_one(corpus: Corpus, sid: str, find: str, occurrence: Optional[int], allow_fuzzy: bool,
                context: int) -> dict:
    """A JSON-ready locate result; never raises for a span problem (the row carries it)."""
    raw = corpus.raw(sid)
    try:
        hit, of = select_span(corpus, sid, find, occurrence, allow_fuzzy)
    except SpanError as exc:
        return _span_error_row(exc, sid, find, raw, context)
    return dict(hit.as_dict(raw, context), located=True, occurrence=1 if occurrence is None else occurrence,
                of=of, find=find, exit=EXIT_OK)


def cmd_locate(args: argparse.Namespace) -> int:
    """The span of one phrase in one source. Exit 0 with the quote, 4 when ambiguous (pass
    --occurrence) or when the phrase only continues a longer word, 5 when nothing matches.
    With --batch, every row of a JSONL file is located in one process (exit 0 only if all did)."""
    corpus = load_corpus(corpus_root(args))
    if args.batch:
        return _locate_batch(corpus, args)
    if not args.sid or not args.find:
        raise Usage("locate needs --sid and --find (or --batch FILE)")
    sid = corpus.resolve_sid(args.sid)
    raw = corpus.raw(sid)
    try:
        hit, of = select_span(corpus, sid, args.find, args.occurrence, args.allow_fuzzy)
    except SpanError as exc:
        if args.json:
            emit_json(_span_error_row(exc, sid, args.find, raw, args.context))
        else:
            _print_span_error(exc, raw, args.context)
        return exc.exit_code
    k = 1 if args.occurrence is None else args.occurrence
    if args.json:
        emit_json(dict(hit.as_dict(raw, args.context), located=True, occurrence=k, of=of, corpus=corpus.provenance()))
    else:
        print(f"LOCATED {sid[:8]} {et.hit_label(hit)} occurrence {k}/{of} raw {hit.start}-{hit.end}")
        print(printable(f"quote: {raw[hit.start:hit.end]!r}"))
        print_hit(hit, raw, args.context)
    return EXIT_OK


def read_batch(path: Path) -> List[dict]:
    """JSONL rows {sid, find, occurrence?, allow_fuzzy?}; any malformed row is a usage error."""
    lines = read_text(Path(path).expanduser(), "batch file").splitlines()
    rows = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise Usage(f"batch line {n} is not JSON: {exc}") from exc
        if not isinstance(row, dict) or not isinstance(row.get("sid"), str) or not isinstance(row.get("find"), str):
            raise Usage(f"batch line {n} needs string sid and find")
        if row.get("occurrence") is not None and not isinstance(row["occurrence"], int):
            raise Usage(f"batch line {n}: occurrence must be an integer")
        rows.append(row)
    if not rows:
        raise Usage(f"batch file {path} holds no rows")
    return rows


def _locate_batch(corpus: Corpus, args: argparse.Namespace) -> int:
    rows = read_batch(args.batch)
    results = []
    for row in rows:
        try:
            sid = corpus.resolve_sid(row["sid"])
        except Usage as exc:
            results.append({"located": False, "sid": row["sid"], "find": row["find"], "error": "Usage",
                            "message": str(exc), "exit": 1})
            continue
        results.append(_locate_one(corpus, sid, row["find"], row.get("occurrence"), bool(row.get("allow_fuzzy")),
                                   args.context))
    failed = sum(1 for r in results if not r["located"])
    if args.json:
        emit_json({"corpus": corpus.provenance(), "rows": len(results), "failed": failed, "results": results})
    else:
        for r in results:
            if r["located"]:
                print(printable(f"LOCATED {r['sid'][:8]} {r['tier']} {r['start']}-{r['end']} {r['text']!r}"))
            else:
                print(printable(f"{r['error'].upper()} {r['sid'][:8]} {r['find']!r}: {r['message']}"))
        print(f"batch: {len(results)} rows, {len(results) - failed} located, {failed} failed")
    return EXIT_OK if not failed else EXIT_HITS


# --------------------------------------------------------------------------- parser


def _window_arg(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"window must be an integer, got {value!r}") from exc
    if not et.MIN_WINDOW <= n <= et.MAX_WINDOW:
        raise argparse.ArgumentTypeError(f"window must be {et.MIN_WINDOW}..{et.MAX_WINDOW}, got {n}")
    return n


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("dump", help="fetch every source's fulltext into the notebook corpus")
    p.add_argument("--notebook", required=True)
    p.add_argument("--refresh", action="store_true")
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("search", help="every hit of a phrase (and its windows/halves) at every tier")
    p.add_argument("phrase")
    add_corpus_opts(p)
    p.add_argument("--sid", help="restrict to one source (prefix ok); never a corpus absence")
    p.add_argument("--role", default="evidence", help="evidence (default), subject, excluded, a comma list, or all")
    p.add_argument("--window", type=_window_arg, default=et.DEFAULT_WINDOW,
                   help=f"sub-needle window, {et.MIN_WINDOW}..{et.MAX_WINDOW}; only the default grades absence")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("locate", help="the span of a phrase in one source; refuses ambiguity")
    p.add_argument("--sid")
    p.add_argument("--find")
    p.add_argument("--batch", help="JSONL rows {sid, find, occurrence?, allow_fuzzy?}; one corpus load")
    add_corpus_opts(p)
    p.add_argument("--occurrence", type=int)
    p.add_argument("--allow-fuzzy", action="store_true")
    p.set_defaults(func=cmd_locate)
