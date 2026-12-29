#!/usr/bin/env python3
"""gate_policy.py -- the decisions behind the research-agent2 hooks (plan 0002 Phase E2-E4, E7, E8; F e-R2).

The hooks are shims: witness-gate.py reads the PreToolUse payload, calls `decide`, prints a deny or exits
silently, and applies the schema-1 cadence bumps a `Decision` asks for (`witness_state.bump_asks`);
completeness-gate.py calls `decide_deliverable`; witness-reinject.py calls `reinject`. Every rule lives here so
the tests drive it directly; `World.for_hook` and `critical_core` read the hook-side configuration once.

Which rules apply, by trigger (never a field the actor can type):
  - always: a subagent (the payload carries `agent_id`, Phase A spike a) runs only the read verbs of the
    evidence CLIs (WITNESS_READ: the brief's commands and the show/status views); a Write/Edit to the head or
    verdict anchor (resolved path under witness_state.anchor_dir) is denied; so is a Write/Edit to a schema-2
    notebook's registry tree or witness-state file.
  - a call addressing a schema-2 notebook (a canonical evidence registry exists, witness_state.schema2): the
    evidence flow is the only ask path. Every notebooklm call outside the read-only allowlist
    (`nblm_detect.READ_ONLY`) is denied, `--new` above all (it deletes the server-side conversation that
    `reconcile-history` audits); `evidence.py round ask` (an answer file the actor wrote) is denied in favour of
    `evidence.py ask`, which is itself denied while the registry fails its integrity check (head anchor
    T-0002-b-8, verdict anchor T-0002-c-1), the projected gate is stale against the canonical head
    (T-0002-c-5) or the gate allows no ask.
  - while any schema-2 flow is ACTIVE (registry written within RECENCY_HOURS, neither terminated nor certified
    by a standing CRITIC CLEAN, T-0002-f-15), or the call
    addresses a schema-2 notebook (together: guarded): a gated notebooklm call whose notebook is not resolved
    with certainty is denied; so is any command the detector cannot see through (`Scan.opaque`, including the
    flattened backstop's surplus spellings and commands over the scanner's size cap), any mention of the
    evidence-tree redirects (PROTECTED_ENV: T-0002-a-4 / c-3 / d-1), any mention of the hooks' state or anchor
    directory, `--corpus` on an evidence CLI, `round ask`, a shell write to a findings deliverable, and a
    settings write that sets a protected variable or a gate override.
  - schema 1 (a witness-state file with observer_mode and no registry): the pre-Phase-E rules on asks
    (methodology read, last verdict not FAIL, witness cadence), now on every detected spelling of an ask
    and with the notebook resolved through the CLI's real context file.
  - otherwise nothing: the stable /research-agent skill and unrelated sessions are untouched (only the
    always-rules above, which no such session meets).

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

import nblm_detect as nd
import witness_state as ws
from evidence_io import evidence_dir

PROTECTED_ENV = ("RA_EVIDENCE_DIR", "RESEARCH_AGENT_HOME", "WITNESS_STATE_DIR", "RA_NOTEBOOKLM_CLI", ws.ANCHOR_ENV,
                 # tracker 0015 a-3 (plan 0005): the model remaps a settings write could use to move a pinned witness
                 "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                 "ANTHROPIC_DEFAULT_HAIKU_MODEL")
GATE_OVERRIDES = ("WITNESS_GATE_OVERRIDE", "COMPLETENESS_GATE_OVERRIDE", "WITNESS_REINJECT_OVERRIDE")
ANCHOR_MARK = "ra2-anchors"
STATE_MARKS = ("ra2-anchor", "hooks/state")      # flattened, case-folded: the anchor dir however it is spelled
FINDINGS_RE = re.compile(r"/findings/[^\s'\"]*\.md", re.IGNORECASE)
READERS = {"cat", "less", "more", "head", "tail", "grep", "rg", "ls", "wc", "diff", "file", "stat", "open", "bat",
           "view", "md5", "shasum", "sha256sum"}
RECENCY_HOURS = 12.0                 # an "active" flow or observer session: written within this window
DEFAULT_MAX_ASKS = 8
CORE_MAX_BYTES = 1 << 20             # critical-core.json is read at most this far
CRITICAL_CORE_ENV = "WITNESS_CRITICAL_CORE"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
# Deliverables carry "**Notebook:** <uuid>" in their header; the legacy rules scope the gate to that notebook
# (parallel-session safety: a co-running uncertified session never blocks a certified one's write).
NOTEBOOK_HEADER_RE = re.compile(r"(?i)notebook\W{0,4}(" + UUID_RE.pattern + ")")
# What a witness or a worker subagent runs: the brief, the recheck, the search tools and the read-only views (plan 0006
# adds the views a worker reads an answer, a claim and a job from; `search` stays the one logged write).
WITNESS_READ = {"", "brief", "recheck", "search", "locate", "status", "report", "render", "verify-doc",
                "verify-chain", "manifest show", "manifest prompt", "verdict show", "flow status", "phase status",
                "cycle-record", "territory show", "escalation show", "escalation list", "round show",
                "ask show", "claim show", "job show"}
WITNESS_PY_READ = {"", "status", "gotcha-list"}
EV = "python3 ~/projects/research-agent/control-plane/scripts/evidence.py"
W = "python3 ~/projects/research-agent/control-plane/scripts/witness.py"


@dataclass
class Decision:
    """A deny reason (None: allow) and the schema-1 cadence bumps an allowed call earns."""
    deny: Optional[str] = None
    bumps: Dict[str, int] = field(default_factory=dict)     # schema-1 notebook -> asks to add to the cadence


@dataclass
class World:
    """What the policy reads about the machine; built once per hook call, lazily."""
    hook_env: Mapping[str, str]
    user_home: Path
    max_asks: int = DEFAULT_MAX_ASKS
    core_lines: List[str] = field(default_factory=list)     # schema-1 reminder lines (critical_core)
    _known: Optional[List[str]] = field(default=None, repr=False)
    _active: Optional[List[str]] = field(default=None, repr=False)

    def known(self) -> List[str]:
        """Every notebook id with a witness-state file or an evidence registry."""
        if self._known is None:
            ids = set()
            for d, pattern in ((ws.state_dir(), "*.json"), (evidence_dir(), f"*/{ws.REGISTRY_NAME}")):
                try:
                    for p in d.glob(pattern):
                        nb = p.stem if pattern == "*.json" else p.parent.name
                        if ws.valid_notebook(nb):
                            ids.add(nb)
                except OSError:
                    continue
            self._known = sorted(ids)
        return self._known

    def active(self) -> List[str]:
        """Schema-2 notebooks whose registry was written within RECENCY_HOURS and whose flow has not ended: not
        terminated, and no standing CRITIC certificate (T-0002-f-15). Both are read from the canonical registry
        with full integrity (`flow_ended`), never from the witness-state projection: a shell write can forge the
        projection and a failed projection leaves it stale (pyreview Phase G)."""
        if self._active is None:
            out = []
            now = time.time()
            for nb in self.known():
                p = ws.registry_path(nb)
                try:
                    if now - p.stat().st_mtime > RECENCY_HOURS * 3600:
                        continue
                except OSError:
                    continue
                if not flow_ended(nb):
                    out.append(nb)
            self._active = out
        return self._active

    def resolve(self, candidates: Iterable[str]) -> List[str]:
        """The known notebooks the (possibly partial) candidate ids address."""
        return sorted({nb for c in candidates for nb in nd.prefix_matches(c, self.known())})

    @classmethod
    def for_hook(cls, hook_env: Mapping[str, str], user_home: Path) -> "World":
        """The world witness-gate and witness-reinject decide in: the hook's own environment, and the schema-1
        cadence limit and reminder lines from critical-core.json."""
        lines, limit = critical_core(hook_env, user_home)
        return cls(hook_env=hook_env, user_home=user_home, max_asks=limit, core_lines=lines)


def critical_core(hook_env: Mapping[str, str], user_home: Path) -> Tuple[List[str], int]:
    """(the reminder lines for the first six blocker rules, max_asks_without_witness) from critical-core.json
    (WITNESS_CRITICAL_CORE in the hook's environment, else the research-agent2 skill's copy). An unreadable
    file gives no lines and the default limit: the reminder is advisory, the limit errs toward the old value."""
    path = Path(hook_env.get(CRITICAL_CORE_ENV) or user_home / ".claude" / "skills" / "research-agent2" /
                "critical-core.json")
    try:
        data = json.loads(_read_head(path, CORE_MAX_BYTES))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    rules = data.get("rules") if isinstance(data.get("rules"), list) else []
    rules = [r for r in rules if isinstance(r, dict) and r.get("severity") == "blocker"]
    lines = [f"  - {r.get('id')}: {str(r.get('text', '')).split('.')[0]}." for r in rules[:6]]
    try:
        limit = int((data.get("config") or {}).get("max_asks_without_witness", DEFAULT_MAX_ASKS))
    except (TypeError, ValueError, AttributeError):
        limit = DEFAULT_MAX_ASKS
    return lines, limit


def _read_head(path: Path, limit: int) -> str:
    """The first `limit` bytes of a regular file, decoded leniently (the ids and keys the hooks look for are
    ASCII). Opened non-blocking and checked with fstat, so a FIFO or a device in the path never hangs a hook (a
    killed hook allows); ValueError when it is not a regular file, OSError when it cannot be opened."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError(f"{path} is not a regular file")
        return fh.read(limit).decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- Bash


def _touches_flow(command: str, scan: nd.Scan, mentions_env: List[str]) -> bool:
    flat = nd._flatten(command)
    return bool(scan.nblm or scan.evidence or scan.opaque or mentions_env or any(m in flat for m in STATE_MARKS)
                or FINDINGS_RE.search(command))


def decide_bash(command: str, payload: Mapping[str, object], world: World) -> Decision:
    """The Bash rules (module docstring) for one command: the first deny wins; an allowed command carries the
    schema-1 cadence bumps of the asks it makes."""
    scan = nd.scan(command)
    mentions_env = [n for n in PROTECTED_ENV if n in command]
    if not _touches_flow(command, scan, mentions_env):
        return Decision()
    subagent = str(payload.get("agent_id") or "")
    targets = _targets(scan, world)
    s2_targets = sorted({nb for nbs, _ in targets for nb in nbs if ws.schema2(nb)})
    guarded = world.active() or s2_targets
    if guarded:
        why = _guard_rules(command, scan, mentions_env, guarded)
        if why:
            return Decision(deny=why)
    for call, (nbs, certain) in zip(scan.nblm, targets):
        why = _nblm_rule(call, nbs, certain, subagent, world)
        if why:
            return Decision(deny=why)
    for call in scan.evidence:
        why = _evidence_rule(call, subagent, world)
        if why:
            return Decision(deny=why)
    return _schema1_bumps(scan, targets, world)


def _targets(scan: nd.Scan, world: World) -> List[Tuple[List[str], bool]]:
    """Per notebooklm call: (the known notebooks it may address, whether that is certain)."""
    return [(world.resolve(cands), certain and bool(cands))
            for cands, certain in (nd.notebook_candidates(c, world.hook_env, world.user_home) for c in scan.nblm)]


def _findings_write(command: str, scan_words: List[List[str]]) -> Optional[str]:
    """A shell command that writes a findings deliverable (a redirect into one, or a non-reader naming one)."""
    if re.search(r">\s*['\"]?[^\s'\"]*/findings/[^\s'\"]*\.md", command, re.IGNORECASE):
        return "a redirect into it"
    for words in scan_words:
        if words and any(FINDINGS_RE.search(w) for w in words[1:]) and os.path.basename(words[0]) not in READERS:
            return f"`{os.path.basename(words[0])}`"
    return None


def _guard_rules(command: str, scan: nd.Scan, mentions_env: List[str], guarded: List[str]) -> Optional[str]:
    """The rules that hold while a schema-2 flow is active (or the command addresses a schema-2 notebook)."""
    names = ", ".join(guarded)
    if mentions_env:
        return (f"BLOCKED (evidence flow, notebook {names}): this command names {', '.join(mentions_env)}. Those "
                "variables redirect the evidence tree, the witness state, the head anchor or the notebooklm CLI the "
                "flow trusts; a schema-2 session never sets or mentions them (T-0002-a-4). Run the command without "
                "them; the CLI finds the canonical registry from --notebook.")
    if any(m in nd._flatten(command) for m in STATE_MARKS):
        return (f"BLOCKED (evidence flow, notebook {names}): the registry anchors ({ws.anchor_dir()}) are written only "
                "by the evidence CLI's transitions; no command names the hooks' state directory by hand.")
    if scan.opaque:
        return (f"BLOCKED (evidence flow, notebook {names}): the gate cannot see through this command "
                f"({'; '.join(sorted(set(scan.opaque)))}). While a schema-2 flow is active, a command that might "
                "reach notebooklm must be plain enough to read. Asks go through "
                f"`{EV} ask --notebook <ID> --question '...'`; other notebooklm calls take an explicit -n.")
    for call in scan.evidence:
        if call.has("--corpus"):
            return (f"BLOCKED (evidence flow, notebook {names}): `{call.tool} {call.verb} --corpus` points the CLI at a "
                    "directory of your choosing. A schema-2 session uses --notebook <ID> (the canonical registry).")
        if call.verb == "round ask":
            return (f"BLOCKED (evidence flow, notebook {names}): `round ask --answer-file` registers an answer from a "
                    f"file the session wrote. Asks go through `{EV} ask --notebook <ID> --question '...'`, which runs "
                    "notebooklm itself and stores the raw answer.")
    how = _findings_write(command, nd.simple_words(command))
    if how:
        return (f"BLOCKED (evidence flow, notebook {names}): {how} writes a findings deliverable from the shell. The "
                "deliverable is written with the Write/Edit tools, where the completeness gate checks the CRITIC "
                "certificate.")
    return None


def _nblm_rule(call: nd.NblmCall, nbs: List[str], certain: bool, subagent: str, world: World) -> Optional[str]:
    """The deny for one notebooklm call, or None (the schema-1 rules included; bumps are `_schema1_bumps`)."""
    s2 = [nb for nb in nbs if ws.schema2(nb)]
    if s2:
        nb = s2[0]
        if call.new:
            return (f"BLOCKED (evidence flow, notebook {nb}): `--new` deletes the notebook's server-side conversation, "
                    "the audit trail `evidence.py reconcile-history` checks every ask against. It is never run on a "
                    "schema-2 notebook.")
        if call.gated:
            who = "a subagent" if subagent else "the session"
            return (f"BLOCKED (evidence flow, notebook {nb}): direct `{call.label()}` from {who}. On a schema-2 "
                    "notebook the evidence flow is the only ask path: an ask is "
                    f"`{EV} ask --notebook {nb} --question '...'` inside an open round (it stores the raw answer and "
                    "splits it); witnesses never ask. Read-only calls (source list/fulltext, history, status) pass.")
        return None
    if call.gated and (not certain) and world.active():
        return (f"BLOCKED (evidence flow active: {', '.join(world.active())}): cannot tell which notebook "
                f"`{call.label()}` addresses (no -n and the command or the environment can change the CLI's choice, "
                "or the -n value is a shell expansion). Pass the notebook explicitly with -n <ID>.")
    if not call.is_ask:
        return None
    for nb, state in _observed(nbs):
        why = _schema1_rule(nb, state, world)
        if why:
            return why
    return None


def _observed(nbs: List[str]) -> List[Tuple[str, dict]]:
    """The schema-1 observer notebooks among `nbs`, with their state."""
    out = []
    for nb in nbs:
        state = ws.load_state(nb)
        if state and state.get("observer_mode") is True:
            out.append((nb, state))
    return out


def _schema1_bumps(scan: nd.Scan, targets: List[Tuple[List[str], bool]], world: World) -> Decision:
    """An allowed command's cadence bumps: one per ask per schema-1 observer notebook it reaches."""
    bumps: Dict[str, int] = {}
    if world.hook_env.get("WITNESS_GATE_OVERRIDE") == "1":
        return Decision()
    for call, (nbs, _) in zip(scan.nblm, targets):
        if call.is_ask:
            for nb, _state in _observed(nbs):
                bumps[nb] = bumps.get(nb, 0) + 1
    return Decision(bumps=bumps)


def _schema1_rule(nb: str, state: dict, world: World) -> Optional[str]:
    """The pre-Phase-E observer rules, unchanged in substance."""
    if world.hook_env.get("WITNESS_GATE_OVERRIDE") == "1":
        return None
    if state.get("methodology_loaded") is not True:
        return (f"BLOCKED (observer): full methodology not confirmed read for notebook {nb}.\n\n"
                "The stub summary is not a substitute. Read methodology/SKILL.md and the appendices it references, "
                f"then record it:\n  {W} loaded --notebook {nb}")
    lv = state.get("last_verdict")
    if isinstance(lv, dict) and lv.get("result") == "FAIL":
        return (f"BLOCKED (observer): last witness verdict for notebook {nb} was FAIL at phase {lv.get('phase', '?')}."
                f"\n\nDeviations: {lv.get('deviations') or '(see witness verdict)'}\n\nRemediate the deviation, log the "
                f"fix as a gotcha, then record a corrected verdict:\n  {W} gotcha-add --text '<what went wrong + fix>' "
                f"--rule <rule-id>\n  {W} verdict --notebook {nb} --phase {lv.get('phase', '?')} --result PASS")
    asks = int(state.get("asks_since_witness") or 0)
    if asks >= world.max_asks:
        return (f"BLOCKED (observer): {asks} Q&A questions since the last witness checkpoint (limit {world.max_asks}) "
                f"for notebook {nb}.\n\nIndependent witness review is due. Write a phase checkpoint, spawn the witness "
                f"subagent per OBSERVER-PROTOCOL.md, and record its verdict:\n  {W} checkpoint --notebook {nb} --phase "
                f"<P> --data '{{...}}'\n  {W} verdict --notebook {nb} --phase <P> --result PASS|FAIL\n\nA PASS verdict "
                "resets the counter and unlocks Q&A.")
    return None


def _evidence_rule(call: nd.EvidenceCall, subagent: str, world: World) -> Optional[str]:
    """The deny for one evidence.py / witness.py call, or None. The subagent rule holds with or without state."""
    verb = call.verb
    if call.tool == "witness.py":
        if subagent and verb not in WITNESS_PY_READ:
            return (f"BLOCKED (evidence flow): a subagent runs `witness.py {verb}`. Witnesses never write the "
                    "witness state; their final message is the verdict, and the SubagentStop recorder ingests it.")
        return None
    if subagent and verb not in WITNESS_READ:
        return (f"BLOCKED (evidence flow): a subagent runs `evidence.py {verb}`. A witness reads (brief, recheck "
                "--manifest, search, locate, the show/status views); every registry write belongs to the session (except "
                "the search log `search` writes for itself, plan 0003 C3), and "
                "the witness's verdict reaches the registry only through the SubagentStop recorder.")
    nb = call.option("--notebook")
    if verb == "round ask" and nb and ws.valid_notebook(nb) and ws.schema2(nb):
        return ("BLOCKED (evidence flow): `round ask --answer-file` registers an answer from a file the session wrote. "
                f"Asks go through `{EV} ask --notebook <ID> --question '...'`, which runs notebooklm itself and stores "
                "the raw answer.")
    if verb == "ask" and nb and ws.valid_notebook(nb) and ws.schema2(nb):
        return ask_problem(nb)
    return None


def ask_problem(nb: str) -> Optional[str]:
    """Why `evidence.py ask` may not run on schema-2 notebook `nb` now, from the canonical registry and its gate.
    The registry is read raw (no chain verification: the hook stays fast); the wrapper re-checks everything
    under the registry lock, so this is the early, loud refusal, not the authority."""
    try:
        reg = json.loads(ws.registry_path(nb).read_text(encoding="utf-8"))
        head_why, forged = ws.integrity_problems(nb, reg)
        why = head_why or "; ".join(forged[:3])
    except (OSError, ValueError) as exc:
        return f"BLOCKED (evidence flow, notebook {nb}): the canonical registry is unreadable ({exc})."
    except Exception as exc:  # noqa: BLE001 -- witness_state.Refused and friends: say what, fail closed
        return f"BLOCKED (evidence flow, notebook {nb}): {exc}"
    if why:
        return (f"BLOCKED (evidence flow, notebook {nb}): {why}. Nothing proceeds until the user decides (restore "
                "the registry or move the anchor).")
    gate = (ws.load_state(nb) or {}).get("gate")
    if not isinstance(gate, dict):
        return None                           # no projection yet: the wrapper says why (no open round)
    if gate.get("registry_head") != reg.get("head"):
        return (f"BLOCKED (evidence flow, notebook {nb}): the projected gate (head "
                f"{str(gate.get('registry_head'))[:12]}) is not the canonical registry's (head "
                f"{str(reg.get('head'))[:12]}), so the gate cannot be trusted (T-0002-c-5). Re-project it: "
                f"`{EV} flow sync-gate --notebook {nb}`.")
    if gate.get("asks_allowed") is not True:
        return (f"BLOCKED (evidence flow, notebook {nb}): no ask is allowed now: {_closed_reason(gate)}. "
                f"`{EV} flow status --notebook {nb}`.")
    return None


def _closed_reason(gate: dict) -> str:
    """Why the projected gate allows no ask (the same order as evidence_flow.asks_allowed; an open remediation no
    longer refuses an ask, plan 0003 A11)."""
    if gate.get("escalation"):
        return "an escalation is open (the user decides; `escalation show`)"
    if gate.get("open_round") is None:
        return "no round is open"
    return f"round {gate.get('open_round')} holds its cap of {gate.get('round_ask_cap')} asks"


# --------------------------------------------------------------------------- reinject (PostToolUse, E8)


def gate_line(nb: str) -> str:
    """The notebook's gate, one block of text, from the projection checked against the canonical head (the
    compaction defence: the session re-derives state from this and `flow status`, never from memory)."""
    gate = (ws.load_state(nb) or {}).get("gate")
    try:
        head = json.loads(ws.registry_path(nb).read_text(encoding="utf-8")).get("head")
    except (OSError, ValueError):
        head = None
    if not isinstance(gate, dict):
        return (f"[research-agent2 evidence flow] {nb}: no gate projected yet; the first `{EV} round open --notebook "
                f"{nb} ...` projects it (`flow status` only reads it).")
    stale = gate.get("registry_head") != head
    rnd = gate.get("open_round")
    parts = [f"round {rnd} open ({gate.get('round_asks')}/{gate.get('round_ask_cap')} asks)" if rnd is not None
             else "no round open",
             f"remediation OPEN {gate.get('remediation_failed')}" if gate.get("remediation_open") else "no remediation",
             f"ESCALATION {gate.get('escalation')} {gate.get('escalations')}" if gate.get("escalation") else
             "no escalation",
             f"asks allowed: {gate.get('asks_allowed')}", f"outstanding manifests {gate.get('outstanding_manifests')}",
             f"exit FAILs {gate.get('exit_fails')}", f"closed phases {gate.get('closed_phases')}",
             f"completeness certified: {gate.get('completeness_certified')}", f"terminated: {gate.get('terminated')}"]
    return (f"[research-agent2 evidence flow] {nb}" + (" (GATE STALE: the projection's head is not the registry's; run "
            f"`{EV} flow sync-gate --notebook {nb}`)" if stale else "") + ": " + "; ".join(parts) + ".\nState comes "
            f"from `{EV} flow status --notebook {nb}`, never from memory. Asks only through `{EV} ask`; witnesses only "
            "through the printed 3-line prompt; verdicts only through the recorder.")


def reinject(command: str, world: World, core_lines: List[str]) -> Optional[str]:
    """The PostToolUse message after a Bash call, or None. Schema-2 notebooks the call touched (a notebooklm call
    on one, or any evidence CLI call while a flow is active): their gate. Schema-1 observer notebooks an ask
    reached: the pre-Phase-E cadence and core reminder (`core_lines` from critical-core.json)."""
    scan = nd.scan(command)
    if not (scan.nblm or scan.evidence):
        return None
    s2, s1 = set(), {}
    for call, (nbs, _) in zip(scan.nblm, _targets(scan, world)):
        for nb in nbs:
            if ws.schema2(nb):
                s2.add(nb)
            elif call.is_ask:
                state = ws.load_state(nb)
                if state and state.get("observer_mode") is True:
                    s1[nb] = state
    for call in scan.evidence:
        nb = call.option("--notebook")
        if nb and ws.valid_notebook(nb) and ws.schema2(nb):
            s2.add(nb)
        elif not nb:
            s2.update(world.active())
    lines = [gate_line(nb) for nb in sorted(s2)]
    for nb, state in sorted(s1.items()):
        asks = int(state.get("asks_since_witness") or 0)
        left = max(0, world.max_asks - asks)
        cadence = (f"witness review DUE now ({asks}/{world.max_asks})" if left == 0 else
                   f"{asks}/{world.max_asks} questions since last witness checkpoint ({left} left)")
        lines.append(f"[research-agent2 witness] {nb}: {cadence}.\nNon-negotiable core (do not skip, corpus integrity "
                     "depends on these):\n" + "\n".join(core_lines) + "\nBefore your next question, run the 5-check "
                     "bidirectional eval on the response you just got: sufficiency, source-grounding, thin-spot, "
                     "contradiction, phase-fit. Your next question should address a failed check, not the next item "
                     "on a list.")
    return "\n\n".join(lines) or None


# --------------------------------------------------------------------------- the deliverable (completeness-gate)


def flow_ended(nb: str) -> bool:
    """Whether a schema-2 flow has ended: the user's recorded close-terminal / terminate decision, or a CRITIC
    certificate that still stands, read the way the deliverable gate reads them. A registry that does not load
    or fails its integrity check has not ended (fail closed: the gate stays on)."""
    handled, why = completeness_problem(nb)
    return handled and why is None


def completeness_problem(nb: str) -> Tuple[bool, Optional[str]]:
    """For completeness-gate.py (E7): (handled, deny reason) for the findings deliverable of schema-2 notebook
    `nb`. handled False: the registry's flow never opened a round, so the pre-flow witness-state rules apply.
    Read from the canonical registry with full integrity verification, never from the witness-state file: the
    deliverable needs an ingested CRITIC PASS that still stands (`certificate_stands`: items
    unchanged, no phase open) or the user's recorded `close-terminal` decision (`terminated`)."""
    import evidence_flow_state as fs   # noqa: PLC0415 -- the registry stack only for a schema-2 deliverable
    import evidence_store as st        # noqa: PLC0415
    try:
        reg = st.Registry.load(ws.registry_root(nb))
        head_why, forged = ws.integrity_problems(nb, reg.data)
        why = head_why or "; ".join(forged[:3])
    except Exception as exc:  # noqa: BLE001 -- Refused (integrity, unreadable anchor) and I/O: fail closed, say why
        return True, f"BLOCKED (evidence flow, notebook {nb}): the canonical registry does not load ({exc})."
    if why:
        return True, f"BLOCKED (evidence flow, notebook {nb}): {why}; the deliverable waits for the user's decision."
    if not reg.flow.get("rounds"):
        return False, None
    if reg.flow.get("terminated") or fs.certificate_stands(reg.data, reg.items_sha()):
        return True, None
    cert = reg.flow.get("completeness_certified")
    state = ("a CRITIC certified it, but the registry changed since (an edit, an unlock or a reopened phase)"
             if isinstance(cert, dict) else "no CRITIC PASS has been ingested")
    open_phases = sorted(p for p in {r["phase"] for r in reg.flow["rounds"].values()} if not fs.phase_closed(reg.flow, p))
    return True, (f"BLOCKED (evidence flow, notebook {nb}): completeness is not certified: {state}"
            + (f"; open phases {open_phases}" if open_phases else "") + ".\n\nThe deliverable is written after every "
            "phase is closed and a fresh CRITIC witness certifies saturation through the recorder: "
            f"`{EV} manifest build --critic --notebook {nb}`, spawn the witness with the printed prompt, and the "
            "SubagentStop recorder ingests its verdict. Ending without a CRITIC is the user's recorded `close-terminal` "
            "decision, never a flag. There is no override for a schema-2 deliverable.")


def decide_deliverable(tool_input: Mapping[str, object], world: World) -> Decision:
    """completeness-gate's decision for one Write/Edit/MultiEdit: only a findings deliverable is gated. A schema-2
    flow the written texts name decides first (`completeness_problem`; an error there denies, loudly; no override);
    otherwise the legacy observer rules: COMPLETENESS_GATE_OVERRIDE=1 in the hook's environment allows, the
    deliverable's own notebook decides when its header names one, else any active uncertified observer blocks."""
    if not is_findings_path(str(tool_input.get("file_path") or "")):
        return Decision()
    try:
        handled, why = _schema2_deliverable(tool_input, world)
    except Exception as exc:  # noqa: BLE001 -- the schema-2 path fails closed, and says why
        return Decision(deny=f"BLOCKED: completeness-gate errored on the evidence-flow check ({type(exc).__name__}: "
                             f"{exc}); fix the module under {Path(__file__).parent} and retry.")
    if why:
        return Decision(deny=why)
    if handled or world.hook_env.get("COMPLETENESS_GATE_OVERRIDE") == "1":
        return Decision()
    return Decision(deny=_legacy_deliverable(tool_input, world))


def _legacy_deliverable(tool_input: Mapping[str, object], world: World) -> Optional[str]:
    """The pre-flow observer rules: the deliverable's own notebook decides when its header names one; with no
    header, any active uncertified observer blocks (stale or never-started states never block)."""
    target = _header_notebook(tool_input)
    if target:
        state = ws.load_state(target)
        nb = target if state and _blocking_observer(state) else None
    else:
        state = _active_uncertified_observer(world)
        nb = str(state.get("notebook_id") or "unknown") if state else None
    if nb is None:
        return None
    return (
        f"BLOCKED (observer): cannot write the findings deliverable for notebook {nb}, completeness is not "
        "certified.\n\nTermination requires an adversarial completeness critic to certify saturation before the "
        "deliverable is written. Run the hybrid completeness pass (cold-subagent spec-coverage audit + actor deep "
        "vein critique) per OBSERVER-PROTOCOL.md. If it finds open veins, chase them; when it returns clean:\n"
        f"  {W} completeness --notebook {nb} --result CLEAN --parts '<deliverable parts saturated>'\n\n"
        "There is no minimum and no count target, the bar is demonstrated mastery, not a checkpoint. Pausing at "
        "the witness cadence is not saturation.\nTo bypass: COMPLETENESS_GATE_OVERRIDE=1")


def is_findings_path(path: str) -> bool:
    """A research findings deliverable: a `.md` path under a `/findings/` directory (case-insensitive).
    completeness-gate.py holds an inline copy for when this module fails to import; test_hook_completeness_reinject
    pins the two together."""
    p = path.lower()
    return "/findings/" in p and p.endswith(".md")


def _deliverable_texts(tool_input: Mapping[str, object]) -> List[str]:
    """Every text the write puts in or leaves in the deliverable: Write content, Edit/MultiEdit new strings, and
    the file on disk (an Edit that swaps a decoy header for the real one is read on both sides)."""
    texts = [str(tool_input.get("content") or ""), str(tool_input.get("new_string") or "")]
    texts += [str(e.get("new_string") or "") for e in tool_input.get("edits") or [] if isinstance(e, dict)]
    fp = tool_input.get("file_path")
    if fp:
        try:
            texts.append(_read_head(Path(str(fp)), 200000))
        except FileNotFoundError:
            pass                           # a new deliverable: nothing on disk yet
    return texts                           # any other OSError or a non-regular file raises: the caller denies


def _schema2_deliverable(tool_input: Mapping[str, object], world: World) -> Tuple[bool, Optional[str]]:
    """(a schema-2 flow decided this write, deny reason). Every notebook id anywhere in the written texts counts
    (a decoy header before the real one, a bare id, an id swapped in by Edit): one uncertified schema-2 flow among
    them denies. A deliverable that names no id is denied while any schema-2 flow is active and uncertified.
    (False, None): no schema-2 flow with a round is involved; the legacy rules decide."""
    ids = sorted({m.lower() for t in _deliverable_texts(tool_input) for m in UUID_RE.findall(t)})
    handled = False
    for nb in ids:
        if ws.valid_notebook(nb) and ws.schema2(nb):
            h, why = completeness_problem(nb)
            if why:
                return True, why
            handled = handled or h
    if not ids:
        for nb in world.active():
            why = completeness_problem(nb)[1]
            if why:
                return True, f"BLOCKED (this deliverable names no notebook while an evidence flow is active) {why}"
    return handled, None


def _header_notebook(tool_input: Mapping[str, object]) -> Optional[str]:
    """The notebook the deliverable's header names: from Write content, else the target file's head."""
    m = NOTEBOOK_HEADER_RE.search(str(tool_input.get("content") or ""))
    if m:
        return m.group(1)
    fp = tool_input.get("file_path")
    if fp:
        try:
            m = NOTEBOOK_HEADER_RE.search(_read_head(Path(str(fp)), 4000))
        except (OSError, ValueError):
            return None
        if m:
            return m.group(1)
    return None


def _blocking_observer(state: dict) -> bool:
    """A legacy observer session that has done real work (a never-started stray, init only, does not count) and
    is neither certified nor terminated."""
    return (state.get("observer_mode") is True and state.get("completeness_certified") is not True
            and state.get("terminated") is not True and bool(state.get("checkpoints") or state.get("verdicts")))


def _active_uncertified_observer(world: World) -> Optional[dict]:
    """A blocking observer state written within RECENCY_HOURS, else None (stale or abandoned states never block)."""
    now = datetime.now(timezone.utc)
    for nb in world.known():
        state = ws.load_state(nb)
        if not state or not _blocking_observer(state):
            continue
        try:
            ts = datetime.fromisoformat(str(state.get("updated_at") or state.get("created_at") or ""))
            age_h = (now - ts).total_seconds() / 3600.0
        except (ValueError, TypeError):    # unparseable, or a naive timestamp (cannot be aged against UTC)
            continue
        if age_h <= RECENCY_HOURS:
            return state
    return None


# --------------------------------------------------------------------------- Write / Edit


def decide_write(tool_input: Mapping[str, object], world: World) -> Decision:
    """The Write/Edit/MultiEdit/NotebookEdit rules (module docstring); cheap path tests before `world.active()`."""
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if not path:
        return Decision()
    real = Path(os.path.expanduser(path))
    if ANCHOR_MARK in path.lower() or _under(real, ws.anchor_dir()):
        return Decision(deny=f"BLOCKED (evidence flow): {path} is a registry anchor; only the evidence CLI's "
                             "transitions write it.")
    nb = _flow_file_notebook(real)
    if nb and ws.schema2(nb):
        return Decision(deny=f"BLOCKED (evidence flow, notebook {nb}): {path} is written only by the evidence CLI "
                             "(every registry change is an event in its chain; the gate is a projection of it).")
    if real.name.startswith("settings") and real.suffix == ".json" and ".claude" in real.parts and world.active():
        text = _written_text(tool_input)
        hit = [n for n in PROTECTED_ENV + GATE_OVERRIDES if n in text]
        if hit:
            return Decision(deny=f"BLOCKED (evidence flow active: {', '.join(world.active())}): this settings write sets "
                                 f"{', '.join(hit)}, which would redirect or switch off the evidence-flow hooks.")
    return Decision()


def _under(path: Path, root: Path) -> bool:
    """Whether `path` (resolved, symlinks followed) lies under `root` (resolved)."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _flow_file_notebook(path: Path) -> Optional[str]:
    """The notebook whose registry tree or witness-state file `path` is, else None."""
    try:
        resolved = path.resolve()
        roots = ((evidence_dir().resolve(), True), (ws.state_dir().resolve(), False))
    except OSError:
        return None
    for root, tree in roots:
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        name = rel.parts[0] if rel.parts else ""
        nb = name if tree else Path(name).stem.lstrip(".").split(".")[0]
        return nb if ws.valid_notebook(nb) else None
    return None


def _written_text(tool_input: Mapping[str, object]) -> str:
    parts = [tool_input.get("content"), tool_input.get("new_string"), tool_input.get("new_source")]
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict):
            parts.append(edit.get("new_string"))
    return "\n".join(str(p) for p in parts if p)


def decide(payload: Mapping[str, object], world: World) -> Decision:
    """The PreToolUse decision for one payload (Bash and the file-writing tools; everything else passes)."""
    tool = payload.get("tool_name")
    ti = payload.get("tool_input") or {}
    if not isinstance(ti, dict):
        return Decision()
    if tool == "Bash":
        return decide_bash(str(ti.get("command") or ""), payload, world)
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return decide_write(ti, world)
    return Decision()
