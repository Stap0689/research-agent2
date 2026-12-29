#!/usr/bin/env python3
"""evidence_gate.py -- one transition on the canonical registry, then the gate projection (plan 0002 Phase D,
T-0002-c-R5).

Every writer of the evidence flow (the CLI verbs, the claims CLI, `search`'s log, `recheck-corpus`, the SubagentStop
recorder, `evidence.py ask`; only `init`, which creates the file, does not) goes through `transaction` (or
`transition`, its function form): take the registry lock, load with full integrity, refuse a registry that is not
the canonical one for its notebook (`observability/evidence/<notebook>`), run the step, save, then rewrite
the witness-state `gate` block through `witness_state.update_gate` and anchor the head outside the project tree
(`witness_state.write_anchor`, T-0002-b-8; `preflight` refuses a registry that does not extend its anchor). The
gate is written after the save, so a projection failure reports the committed head and names the repair
(`flow sync-gate`) instead of looking like a refusal of the transition itself.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, Tuple, TypeVar

import evidence_flow as fl
import evidence_store as st
import witness_state as ws
from evidence_corpus import Corpus, load_corpus
from evidence_io import DeadEnd, ProjectionFailed, Refused, Usage, evidence_dir, read_json  # noqa: F401 (re-export)

T = TypeVar("T")


def canonical_root(notebook: object) -> Path:
    return ws.registry_root(str(notebook))


def preflight(reg: st.Registry) -> None:
    """The canonical-registry check, before a transition writes: a scratch `--corpus` copy carrying a real
    notebook id must not move that notebook's flow or gate."""
    nb = reg.data.get("notebook")
    if not ws.valid_notebook(nb):
        raise Refused(f"registry notebook {nb!r} is not a NotebookLM id; the evidence flow needs one (the gate is "
                      "projected into witness-state/<notebook>.json)")
    if canonical_root(nb).resolve() != reg.root.resolve():
        raise Refused(f"registry at {reg.root} is not the canonical registry for {nb}; the evidence flow runs only on "
                      "the canonical registry (observability/evidence/<notebook>)")
    why, forged = ws.integrity_problems(nb, reg.data)
    if why:
        raise Refused(f"{why} (anchor {ws.anchor_path(nb)}); the flow is stopped and nothing was written. A rollback "
                      "or a rewritten chain is the user's to decide (restore the registry, or move the anchor by hand)")
    if forged:
        raise Refused(f"{'; '.join(forged[:5])}{' ...' if len(forged) > 5 else ''} (verdict anchor "
                      f"{ws.verdict_anchor_path(nb)}): a verdict or lock no witness ingest produced. The flow is stopped "
                      "and nothing was written; the user decides")


def project_gate(reg: st.Registry) -> Path:
    """Write the gate projection for a registry just saved (same guards as `preflight`), then anchor the head
    outside the project tree (T-0002-b-8), so a later truncation of the chain is refused."""
    preflight(reg)
    path = ws.update_gate(reg.data["notebook"], fl.gate_block(reg))
    ws.write_anchor(reg.data["notebook"], reg.data.get("head"), reg.data["events"], reg.items_sha())
    return path


def runs_flow(reg: st.Registry) -> bool:
    """The registry runs a schema-2 flow (it has rounds)."""
    return bool(reg.flow.get("rounds"))


@contextmanager
def transaction(root: Path, *, paused_ok: bool = False, ignore: Tuple[str, ...] = (),
                scratch_ok: bool = False) -> Iterator[st.Registry]:
    """The one registry write path (T-0003-c-R1): take the registry lock, load, refuse a paused registry, refuse a
    registry that is not the canonical one or fails its anchors (`preflight`), yield, save, then project the gate
    and anchor the head while the lock is still held, so two writers (the session's CLI and the SubagentStop
    recorder) never project out of order. `paused_ok` is for the user-only escalation resolve and phase close, and
    for a search's log; `ignore` names escalation kinds that do not pause this writer. `scratch_ok` (the claims CLI
    and `search`): a registry that runs no flow (no rounds: a scratch or pre-flow registry) is written with neither
    the preflight nor the projection; a flow registry gets both. A DeadEnd raised in the block leaves with `root`
    set, so its handler raises the STEER on this registry (`steer`). A projection failure raises ProjectionFailed,
    naming the committed head and the repair."""
    failed: list = []

    def project(saved: st.Registry) -> None:
        if scratch_ok and not runs_flow(saved):
            return
        try:
            project_gate(saved)
        except Exception as exc:  # noqa: BLE001 -- after the save: reported below as COMMITTED, never internal error
            failed.append(exc)
    try:
        with st.open_registry(root, paused_ok=paused_ok, after_save=project, ignore=ignore) as reg:
            if not scratch_ok or runs_flow(reg):
                preflight(reg)
            yield reg
    except DeadEnd as exc:
        exc.root = root
        raise
    if failed:
        exc = failed[0]
        why = str(exc) if isinstance(exc, Refused) else f"{type(exc).__name__}: {exc}"
        raise ProjectionFailed(f"transition COMMITTED (registry head {str(reg.data.get('head'))[:12]}) but the gate "
                               f"projection failed: {why}; run `evidence.py flow sync-gate`") from exc


def transition(root: Path, fn: Callable[[st.Registry, Optional[Corpus]], T], *, corpus: bool = False,
               paused_ok: bool = False, ignore: Tuple[str, ...] = (), scratch_ok: bool = False
               ) -> Tuple[st.Registry, T]:
    """Run fn(reg, corpus-or-None) inside one `transaction` and return (the saved registry, fn's result)."""
    loaded = load_corpus(root) if corpus else None
    with transaction(root, paused_ok=paused_ok, ignore=ignore, scratch_ok=scratch_ok) as reg:
        out = fn(reg, loaded)
    return reg, out


def steer(exc: DeadEnd, render: bool = True) -> Tuple[dict, str]:
    """Raise the STEER escalation a DeadEnd names (plan 0004 R2), or find the identical one already open, in its own
    transition under `paused_ok`; return (the escalation, its card, or "" when `render` is False: the SubagentStop
    recorder skips the card's option predictions, which deep-copy the registry, to stay well inside its hook timeout).
    Nothing of the refused step was written."""
    import evidence_escalation as es  # noqa: PLC0415 -- the escalation stack only on this path
    if exc.root is None:
        raise Refused(f"{exc} (a dead end with no registry to raise its STEER on)")

    def step(reg: st.Registry, _c: Optional[Corpus]) -> dict:
        return es.raise_steer(reg, exc.blocked, str(exc), exc.correction, exc.phase, by="tool")
    reg, esc = transition(exc.root, step, paused_ok=True)
    return esc, (es.card(reg, esc) if render else "")


def registry_root_for_manifest(prefix: str, notebook: Optional[str] = None) -> Path:
    """The canonical registry that holds a manifest with this sha prefix (the brief's command names no
    notebook). Registry files are byte-scanned for the prefix first and parsed only when they contain it; the
    caller loads the winner properly."""
    if notebook:
        return canonical_root(notebook)
    needle = prefix.encode("ascii", "ignore")
    hits = []
    for path in sorted(evidence_dir().glob(f"*/{st.REGISTRY_NAME}")):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if needle not in raw:
            continue
        try:
            doc = read_json(path, "registry")
        except Refused:
            continue
        manifests = ((doc.get("flow") or {}).get("manifests") or {}) if isinstance(doc, dict) else {}
        if any(sha.startswith(prefix) for sha in manifests):
            hits.append(path.parent)
    if len(hits) != 1:
        raise Usage(f"{len(hits)} registries hold a manifest {prefix}; pass --notebook")
    return hits[0]
