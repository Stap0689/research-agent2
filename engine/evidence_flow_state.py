#!/usr/bin/env python3
"""evidence_flow_state.py -- the flow contract (plan 0002 Phase D, T-0002-c-R1).

The vocabulary of the round / manifest / verdict state machine in one module that depends only on
`evidence_text` and `evidence_io`: the status constants, the closed enums (`Role`, `Reason`,
`Outcome`, `EscalationKind`, `ThreadStatus`), the exact witness prompt and the commands a brief gives,
`default_flow()`, and the pure readers over a registry's `flow` block. The store, the flow, the recheck,
the verdict ingest and `witness.py` import it; the SubagentStop recorder and the Phase E hooks read the
vocabulary here without loading the corpus stack.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

import evidence_text as et
from evidence_io import now
from evidence_schema import ITEM_KINDS

# ----- status vocabularies (strings persisted in the registry)
ROUND_OPEN, ROUND_CLOSED = "OPEN", "CLOSED"
OUTSTANDING, INGESTED, VOID = "OUTSTANDING", "INGESTED", "VOID"      # manifest records
ESC_OPEN, ESC_RESOLVED = "OPEN", "RESOLVED"                          # escalations
PHASE_OPEN, PHASE_CLOSED = "OPEN", "CLOSED"                          # phases
ROUND_ASK_CAP = 5          # asks per round (plan: 4-5); more asks go into a new round
EXIT_STALL_AT = 2          # consecutive exit FAILs that raise EXIT_STALL (memory: witness-loop-needs-cost-ceiling)
ITEM_STALL_AT = 2          # remediation witnesses that FAIL one item's LINEAGE before it escalates (plan 0003 A8)
ROUND_STALL_AT = 3         # in-round cycles (remediation, tiebreak, residue builds) whose FAIL raises ROUND_STALL (A9)
SHOWN_HASH_LEN: int = 12   # chars of an item hash the brief prints; a verdict may echo exactly that prefix (F5)
SAMPLE_SIZE = 30           # items in a round's one calibration sample shard (plan 0003 B2)
SAMPLE_HINT_RATE = 0.20    # a sample first-pass FAIL rate above this prints "consider --full" (a hint, never a gate)
# Plan 0006 J (user decision, 2026-11-07; G6 I-2, A-4, A-17): no character cap on any text a worker or the actor writes
# (eval fields, misreadings, lead text, dispositions, whys, notes) and none on what a brief or card shows of it. G6 spent
# 672,398 tokens re-spawning workers for 1-2 character overruns, and a witness card that cut text PASSed what it had
# not read. The brief shows every field whole; the recorder refuses on content, never on length.
# Plan 0005 B5 (G3 actor errors a-2, a-3: dispositions and evals written from a terminal print that cut every sentence
# at 160 characters without saying so): `ask` prints every sentence whole up to this many sentences, and says so when
# it cuts them.
ASK_PRINT_FULL_MAX, ASK_PRINT_WIDTH = 40, 160
# Plan 0005 B8: the phase whose judging exit needs a recorded falsification probe (methodology SKILL.md 3B, Alexander's
# Question: the one blocker-severity rule that had `enforced_by: none`), and the probe kinds `ask --probe` accepts.
CENTRAL_PHASE = "3B"
PROBE_FALSIFICATION = "falsification"
PROBE_KINDS = (PROBE_FALSIFICATION,)
# Plan 0005 A7 / T-0005-a-R3: the two kinds of phase reopen a record's `reopens` entries carry.
REOPEN_ACTOR, REOPEN_LOCK_RELEASE = "actor", "lock-release"
EVAL_USAGE = ("`round eval {aid} --sufficiency ... --grounding ... --thin-spots L<n>,...|none --contradiction ...|none "
              "--phase-fit P`")

# The scope keys of a manifest, in the order a brief renders them: an explicit reordering of the one
# kind list (evidence_schema.ITEM_KINDS), never a second list (T-0002-c-15).
_SCOPE_ORDER = ("claim", "ask", "lead", "finding")
SCOPE_KEYS: Tuple[Tuple[str, str], ...] = tuple(sorted(ITEM_KINDS, key=lambda kv: _SCOPE_ORDER.index(kv[0])))
SCOPE_KEY_OF = dict(SCOPE_KEYS)
SEVERITIES = ("minor", "major", "blocker")      # a FAIL entry's severity, when given


class Role(et.StrEnum):
    """Who a manifest is for: a round witness (a calibration sample or the full round), a finding witness over a
    finding and its unlocked supports (plan 0003 B3), a remediation witness, the tiebreak witness over CONTESTED
    items (plan 0003 D2), the phase-exit witness, or the completeness CRITIC over the whole registry. Plan 0006: the
    three WORKER roles, whose subagent returns DATA the recorder applies through the registry's verbs, never a
    verdict: the ASK worker (an answer's eval and drafted claims), the DISPOSE worker (a round's leads), the
    REMEDIATE worker (the FAIL set, re-read whole) and (plan 0006 H3) the COVER worker (a mapped phase's OPEN threads
    backed from the claims the phase already holds)."""
    ROUND = "ROUND"
    FINDING = "FINDING"
    REMEDIATION = "REMEDIATION"
    TIEBREAK = "TIEBREAK"
    EXIT = "EXIT"
    CRITIC = "CRITIC"
    ASK = "ASK"
    DISPOSE = "DISPOSE"
    REMEDIATE = "REMEDIATE"
    COVER = "COVER"
    FINDINGS = "FINDINGS"      # plan 0006 K (K-10): drafts the findings the deliverable rests on, from the graded claims


# A FAIL in these roles on content a witness PASSed before (same content hash and grade) is a contradiction to be
# settled by one tiebreak witness, not a remediation; in the other roles a FAIL is final (remediation, tiebreak).
CONTESTABLE_ROLES = frozenset({Role.ROUND, Role.FINDING, Role.EXIT})
CYCLE_ROLES = frozenset({Role.REMEDIATION, Role.TIEBREAK})      # every build of these counts as an in-round cycle
# Plan 0006 R1/R4: a worker is a witness in transport (same spawn, prompt, frozen brief, proof of read, pin, sibling
# rule, death handling) whose ingest writes a job `J<n>` in `flow.jobs`, never a verdict. A job locks, FAILs, contests
# and disputes nothing, counts as no in-round cycle and moves no exit streak; its run and tokens enter the alarm tally
# from Phase C (`evidence_alarm.tally` over `jobs_in_order`).
WORKER_ROLES = frozenset({Role.ASK, Role.DISPOSE, Role.REMEDIATE, Role.COVER, Role.FINDINGS})
JOB_APPLIED, JOB_PARTIAL, JOB_REFUSED = "APPLIED", "PARTIAL", "REFUSED"     # a job's result
# The sections an ASK worker shard's output is applied in: the first shard of a build carries both, every later
# (CLAIMS-only) shard the claims alone (`evidence_flow._ask_job_part`, `evidence_worker`, `evidence_worker_brief`).
SECTION_EVAL, SECTION_CLAIMS = "eval", "claims"
SECTION_EVAL_CLAIMS = f"{SECTION_EVAL}+{SECTION_CLAIMS}"
SECTION_DISPOSE = "dispositions"          # the one section of a DISPOSE worker's output (plan 0006 B3)
SECTION_REMEDIATE = "remediate"           # the one section of a REMEDIATE worker's output (plan 0006 C2)
SECTION_COVER = "threads"                 # the one section of a COVER worker's output (plan 0006 H3)
SECTION_FINDINGS = "findings"             # the one section of a FINDINGS worker's output (plan 0006 K, K-10)
COVER_RULES = 2                           # stamped on an applied COVER job; 2 = labels resolve to the stored key (I-4)
# The seven REMEDIATE actions (plan 0006 C2) and the item kinds each applies to; `contest` writes nothing and is
# recorded on the job so the next `--remediate` build carries `--contest`.
REMEDIATE_ACTIONS: Dict[str, Tuple[str, ...]] = {
    "retire-successor": ("claim", "lead"), "regrade": ("claim",), "split": ("claim",), "retire": ("claim", "lead"),
    "re-eval": ("ask",), "re-dispose": ("lead",), "contest": ("claim", "lead", "ask"),
}
# The provenance prefixes `Registry._record(by=)` carries (plan 0006): a worker job's apply, or a recorded decision
# applied by `escalation resolve`. An event with neither is the actor's own judgment, which `report` counts (R6).
BY_WORKER, BY_DECISION = "worker ", "decision "
# The ops `report` counts as judgment events (plan 0006 C3): every write that grades, evaluates, disposes or decides
# what a claim or lead says. Finding ops stay the actor's (Q6, out of scope). `territory-propose` (plan 0006 H3) is the
# coverage judgment: which claims back a thread, a COVER worker's or the actor's.
JUDGMENT_OPS = ("ask-eval", "claim-add", "claim-grade", "claim-retire", "claim-absent", "claim-dispose-hit",
                "lead-add", "lead-dispose", "lead-retire", "territory-propose", "finding-add")


def sections_of(m: dict) -> List[str]:
    """The sections an ASK worker manifest's output is applied in, from its `job.section` (`eval+claims` or `claims`);
    a DISPOSE manifest has no sections (its output is one list of dispositions)."""
    section = str((m.get("job") or {}).get("section") or "")
    return [s for s in (SECTION_EVAL, SECTION_CLAIMS) if s in section.split("+")]


def job_item(m: dict) -> Optional[str]:
    """What a worker manifest works on, as the job record names it: the ask of an ASK job (`A4`), the round of a
    DISPOSE job (`R2`), the FAILED items of a REMEDIATE job joined (`C5+C8+A6`), the phase and territory version of a
    COVER job (`3A:v1`). Two jobs on the same item in a row are the repeat-refusal unit
    (`evidence_worker._repeat_refusal`)."""
    job = m.get("job") or {}
    if m.get("role") == Role.DISPOSE:
        return f"R{job.get('round')}" if job.get("round") is not None else None
    if m.get("role") == Role.REMEDIATE:
        return "+".join(sorted(job.get("items") or [], key=id_order)) or None
    if m.get("role") == Role.COVER:
        return f"{job.get('phase')}:v{(job.get('territory') or {}).get('version')}"
    if m.get("role") == Role.FINDINGS:
        return "findings"
    return job.get("ask")


class Reason(et.StrEnum):
    """The closed FAIL reason codes (plan section 3, Verdict). OTHER needs a note. SKIP-WRONG retired with sentence
    skips (plan 0003 B1); a verdict recorded before then keeps the string it carried."""
    FALSE_ABSENT = "FALSE-ABSENT"
    FALSE_PRESENT = "FALSE-PRESENT"
    SPAN_NOT_SUPPORTING = "SPAN-NOT-SUPPORTING"
    OVERSTATED = "OVERSTATED"
    MISATTRIBUTED = "MISATTRIBUTED"
    SPLICE = "SPLICE"
    NEEDLE_INADEQUATE = "NEEDLE-INADEQUATE"
    HIT_MISDISPOSED = "HIT-MISDISPOSED"
    TIER_OVERCLAIM = "TIER-OVERCLAIM"
    INDEPENDENCE_WRONG = "INDEPENDENCE-WRONG"
    COMPOUND = "COMPOUND"
    VAGUE = "VAGUE"
    ONE_DIRECTIONAL = "ONE-DIRECTIONAL"
    LEAD_UNDISPOSED = "LEAD-UNDISPOSED"
    DISPOSITION_UNSUPPORTED = "DISPOSITION-UNSUPPORTED"
    LOAD_BEARING_UNFLAGGED = "LOAD-BEARING-UNFLAGGED"
    ORIGIN_WRONG = "ORIGIN-WRONG"
    OTHER = "OTHER"


# Reasons that are claims about corpus text: the FAIL must carry at least one segment the tool
# re-locates. For the others (wording, lead and origin bookkeeping) evidence may be omitted (null or
# absent), but an evidence object that is given must be well-formed and every segment must re-locate.
EVIDENCE_REASONS = frozenset({Reason.FALSE_ABSENT, Reason.FALSE_PRESENT, Reason.SPAN_NOT_SUPPORTING,
                              Reason.OVERSTATED, Reason.MISATTRIBUTED, Reason.SPLICE, Reason.NEEDLE_INADEQUATE,
                              Reason.HIT_MISDISPOSED, Reason.INDEPENDENCE_WRONG, Reason.ONE_DIRECTIONAL,
                              Reason.DISPOSITION_UNSUPPORTED})


# The reasons that can reopen a LOCKED item (closed passes, user decision 2026-12-26): the corpus shows the passed content
# is wrong. Any other FAIL on it (thin, vague, compound, overstated, OTHER) is logged and the pass stands: a later
# witness sees a locked item only as shortened context, and detail lost in a summary is not a fault in the item.
DISPUTE_REASONS = frozenset({Reason.FALSE_ABSENT, Reason.FALSE_PRESENT, Reason.SPAN_NOT_SUPPORTING,
                             Reason.MISATTRIBUTED, Reason.SPLICE})


class Outcome(et.StrEnum):
    """What ingest did with one verdict entry."""
    LOCKED = "LOCKED"                    # PASS on the scoped hash: locked
    PASS_RECORDED = "PASS-RECORDED"      # PASS on a load-bearing finding short of 2 independent PASSes, or on a
                                         # finding something it rests on is not locked (plan 0003 B3): held
    UNGRADED = "UNGRADED"                # PASS on a claim still graded PENDING: nothing to lock (plan 0003 A4 backstop)
    FAILED = "FAILED"                    # FAIL with valid evidence: into remediation
    CONTESTED = "CONTESTED"              # FAIL contradicting a prior PASS at the same content and grade: tiebreak (D2)
    DISPUTE = "LOCK-DISPUTE"             # FAIL on a locked, unchanged item: escalated, item untouched
    PINNED = "LOCK-PINNED"               # FAIL on a locked item that the user pinned (keep-lock), or for a
                                         # reason outside DISPUTE_REASONS: logged, not escalated; the pass stands
    STALE = "STALE"                      # the hash judged is not the scoped/current hash: stays pending
    INVALID = "INVALID"                  # malformed entry, unknown reason, or evidence that does not re-locate
    IGNORED = "IGNORED"                  # PASS on a FAILED item outside a remediation manifest
    UNJUDGED = "UNJUDGED"                # in scope, absent from the verdict
    OUT_OF_SCOPE = "OUT-OF-SCOPE"        # not in scope and not a lock dispute: logged, never blocks


class EscalationKind(et.StrEnum):
    """What pauses a phase until the user's prompted decision is recorded (plan section 3, D5)."""
    LOCK_DISPUTE = "LOCK_DISPUTE"              # a witness FAILs a locked, unchanged item
    EXIT_STALL = "EXIT_STALL"                  # EXIT_STALL_AT consecutive exit FAILs in one phase
    BOUNDARY_DISPUTE = "BOUNDARY_DISPUTE"      # an exit witness FAILs a frozen BOUNDARY thread with locating evidence
    ITEM_STALL = "ITEM_STALL"                  # one item's lineage FAILed by ITEM_STALL_AT remediation witnesses
    ROUND_STALL = "ROUND_STALL"                # a round's ROUND_STALL_AT-th in-round cycle still FAILs (plan 0003 A9)
    CLOSE_BY_DECISION = "CLOSE_BY_DECISION"    # the actor asks to close a phase without a clean exit
    UNRECORDED_ASK = "UNRECORDED_ASK"          # reconcile-history: a server turn no ask holds, or an ask no turn holds
    TERMINATE = "TERMINATE"                    # the actor asks to end the whole flow (T-0002-f-15): no round needed
    STEER = "STEER"                            # a dead end (plan 0004 R2): the tool or the actor shows the block and the fix
    BUDGET_ALARM = "BUDGET_ALARM"              # a spend threshold crossed (plan 0004 R4): a prompt, never a ceiling


# The options each escalation offers; `escalation resolve --decision` must be one of `options_for(esc)`.
ESCALATION_OPTIONS: Dict[str, Tuple[str, ...]] = {
    EscalationKind.LOCK_DISPUTE: ("keep-lock", "reopen"),
    EscalationKind.EXIT_STALL: ("continue", "close-by-decision", "close-terminal"),
    EscalationKind.BOUNDARY_DISPUTE: ("keep-boundary", "reopen-thread"),
    EscalationKind.ITEM_STALL: ("continue", "retire"),
    EscalationKind.ROUND_STALL: ("retire-remaining", "continue"),
    EscalationKind.CLOSE_BY_DECISION: ("close", "close-terminal", "continue"),
    EscalationKind.UNRECORDED_ASK: ("acknowledge", "retire-claims"),
    EscalationKind.TERMINATE: ("terminate", "continue"),
    EscalationKind.STEER: ("accept-correction", "continue", "close-by-decision", "terminate"),
    EscalationKind.BUDGET_ALARM: ("continue", "close-by-decision", "terminate"),
}
# The decisions `phase close --by-decision` accepts; `close-terminal` also marks the research terminated (the
# completeness gate reads that instead of a CRITIC CLEAN), so the choice is the user's recorded decision, never
# a CLI flag.
CLOSING_DECISIONS = frozenset({"close-by-decision", "close", "close-terminal"})
TERMINAL_DECISIONS = frozenset({"close-terminal"})
# The kinds whose `terminate` option ends the whole flow on resolve (es.terminate).
TERMINATING_KINDS = frozenset({EscalationKind.TERMINATE, EscalationKind.STEER, EscalationKind.BUDGET_ALARM})
# The two plan 0004 kinds: their options depend on the card (`options_for`) and the record lists their decisions.
STEERING_KINDS = frozenset({EscalationKind.STEER, EscalationKind.BUDGET_ALARM})
# A witness that already ran is ingested while only these escalations are open (plan 0004 A6: an alarm prompts and
# never discards spend made; a STEER never conflicts with an ingest, and pausing the recorder on one would let a raise
# timed just before a FAIL drop that FAIL). The CLI's `verdict ingest` and the SubagentStop recorder both use it.
INGEST_IGNORES = (EscalationKind.BUDGET_ALARM, EscalationKind.STEER)
# The corrections a STEER's `accept-correction` may apply (plan 0004 R1 mitigation): each is validated against the
# tool's own dead-end predicate when it is raised and again when it is applied, and runs through the store's verbs.
CORRECTION_VERBS = ("drop-remediation", "release-witness", "finding-retire")

# BUDGET_ALARM thresholds (plan 0004 A6; the plan 0003 pass bars, re-based from G3). Crossing one raises one card;
# `continue` moves that threshold to max(threshold, value) + its step. Nothing ever refuses on spend.
ALARM_RUNS_PER_PHASE = 8
ALARM_TOKENS_PER_PHASE = 800_000
ALARM_TOKENS_RUN = 3_000_000
# Yield, not only spend (plan 0005 A4, R3): procedurally refused witness runs in one phase. A threshold is the most a
# phase takes without a card, so 1 raises the card on the second refusal (G3 replay: after V2, at 162,713 tokens, not
# after V9); a `continue` adds the step.
ALARM_REFUSED_PER_PHASE = 1
ALARM_REFUSED_STEP = 2
# The witness model pin (plan 0005 A5): set once at `init`, the form the Agent tool's `model` field accepts. The id the
# sidechain records (`claude-opus-5-5` and so on) is observed, never pinned: a spawn cannot carry it.
WITNESS_MODEL_ALIASES = ("opus", "sonnet", "haiku", "fable")


def witness_model(flow: dict) -> Optional[str]:
    """The run's witness model pin, or None (inherit: the spawn carries no `model`)."""
    return flow.get("witness_model") or None


def witness_models(flow: dict) -> dict:
    """{pin, observed: {model id: runs}} over every verdict and death (plan 0005 A5); a run recorded before the model
    was observed counts as `unknown`."""
    runs = list(flow["verdicts"].values()) + [d for rec in flow["manifests"].values() for d in died(rec)]
    return {"pin": witness_model(flow), "observed": dict(Counter(str(r.get("model_observed") or "unknown") for r in runs))}


def spawn_line(pin: Optional[str]) -> str:
    """How the witness Agent call is made, printed under every prompt (plan 0005 A5): the recorder refuses any other."""
    model = f"`model: {pin}` (this run's witness model pin)" if pin else "no `model` (this run has no witness model pin)"
    return f"Agent call: subagent_type Explore, the prompt above verbatim, {model}; never `effort` or `isolation`"


# How a witness recorded as dead on a manifest died (`record_death`): killed by the infrastructure (INFRA_STOP), or
# released by the user's STEER decision (an unreadable transcript). Only the first is an infrastructure stop.
DEATH_INFRA, DEATH_RELEASED = "infra", "released"


def options_for(esc: dict) -> Tuple[str, ...]:
    """The options this escalation offers: its kind's list, minus `accept-correction` when a STEER records no
    correction and minus `close-by-decision` when a STEER or BUDGET_ALARM names no phase (there is nothing to close)."""
    opts = ESCALATION_OPTIONS[esc["kind"]]
    if esc["kind"] in STEERING_KINDS:
        opts = tuple(o for o in opts if (o != "accept-correction" or esc.get("correction"))
                     and (o != "close-by-decision" or esc.get("phase")))
    return opts


class ThreadStatus(et.StrEnum):
    """A territory thread's state as the actor set it: still to chase, covered by claims, or at the
    corpus boundary (backed by an ABSENCE claim through a BOUNDARY lead)."""
    OPEN = "OPEN"
    COVERED = "COVERED"
    BOUNDARY = "BOUNDARY"


# ----- the exact witness prompt and the commands its brief gives
SCRIPT = "~/projects/research-agent/control-plane/scripts/evidence.py"
PROMPT_HEAD = "RA2-WITNESS v1"
PROMPT_RE = re.compile(re.escape(PROMPT_HEAD) + r" notebook=([0-9a-fA-F-]{8,64}) manifest=([0-9a-f]{12}) "
                       r"nonce=([0-9a-f]+) role=([A-Z]+)")
RECHECK_HEAD = "RA2-RECHECK"
RECHECK_RE = re.compile(re.escape(RECHECK_HEAD) + r" manifest=([0-9a-f]{12}) result=(CLEAN|CHANGED|DRIFT) items=(\d+) "
                        r"registry=(\S+)")


def truncation_line(a: dict) -> Optional[str]:
    """The line `ask` prints under an answer it cut (plan 0005 B5: more than ASK_PRINT_FULL_MAX sentences, each shown to
    ASK_PRINT_WIDTH characters), and that `round eval` and `lead dispose --ask` repeat for such an answer, or None."""
    n = len(a.get("sentences") or [])
    if n <= ASK_PRINT_FULL_MAX:
        return None
    return (f"  {a['id']}: {n} sentences, each printed cut to {ASK_PRINT_WIDTH} characters; `ask show {a['id']}` "
            "prints them whole (write evals and dispositions from the whole answer)")


def round_attempts(flow: dict, n: Optional[int]) -> List[dict]:
    """The failed ask attempts (`X<n>`, plan 0004 B4) recorded under round n, oldest first; they count against the
    round's ask cap like asks (plan 0005 B2: the counter shows them)."""
    return [f for f in (flow.get("reconcile") or {}).get("failed_asks") or [] if n is not None and f.get("round") == n]


def probe_asks(asks: Dict[str, dict], kind: str, phase: Optional[str] = None) -> List[str]:
    """The active asks tagged `--probe <kind>` (plan 0005 B8), in id order; with `phase`, those of that phase only."""
    return sorted((aid for aid, a in asks.items() if a.get("probe") == kind and a.get("status") == "ACTIVE"
                   and (phase is None or a.get("phase") == phase)), key=id_order)


def phase_reopens(rec: dict) -> List[dict]:
    """A phase record's reopen history, oldest first, each entry with its `kind` (`actor`: `phase reopen`;
    `lock-release`: an unlock, a dependency change or a corpus recheck inside a closed phase). A record from before
    plan 0005 A7 carries only `reopened` (its latest), and an entry from before T-0005-a-R3 names no kind: `by ==
    "actor"` was the actor's, anything else a release."""
    entries = rec.get("reopens") or ([rec["reopened"]] if rec.get("reopened") else [])
    return [dict(e, kind=e.get("kind") or (REOPEN_ACTOR if e.get("by") == "actor" else REOPEN_LOCK_RELEASE))
            for e in entries]


def latest_reopen(rec: dict) -> Optional[dict]:
    """The most recent reopen of a phase record (with its `kind`), or None (pyreview B Architecture: one read path for
    the history, so the escalation guard and `phase reopen`'s print never read a stale `reopened` field)."""
    history = phase_reopens(rec)
    return history[-1] if history else None


def parse_recheck(line: str) -> Optional[Tuple[str, str]]:
    """`(sha12, result)` of an RA2-RECHECK line (result CLEAN, CHANGED or DRIFT), or None for any other line
    (T-0005-a-R1: the verdict reader asks for the fields, never for a regex group)."""
    mt = RECHECK_RE.match(line.strip())
    return (mt.group(1), mt.group(2)) if mt else None


def brief_command(sha12: str) -> str:
    """The canonical command the prompt and brief print; ingest accepts any Bash command that invokes it
    (`invocation_re`) and judges the page markers in its output (plan 0005 A2)."""
    return f"python3 {SCRIPT} brief --manifest {sha12}"


def brief_page_command(sha12: str, page: int) -> str:
    """The command for one page of a brief too large to land whole in a tool result (plan 0004 Phase C).
    Page 1 is served by `brief_command` itself, so the pages a witness must additionally run are 2..M."""
    return f"{brief_command(sha12)} --page {page}"


# Page markers (plan 0005 A1): every brief page, a one-page brief included, opens with a header line and closes with a
# footer line naming page k of N, the manifest and the hash of the lines between them. Proof of read (A2) is every
# page's marker pair, with a matching body hash, in the output of a command that ran the brief: an effect, never a
# spelling. A `head` that cuts a page removes its footer.
PAGE_HEAD, PAGE_END = "RA2-BRIEF-PAGE", "RA2-BRIEF-END"
BRIEF_PAGE_RE = re.compile(re.escape(PAGE_HEAD) + r" (\d+) of (\d+) manifest ([0-9a-f]{12})")
BRIEF_END_RE = re.compile(re.escape(PAGE_END) + r" (\d+) of (\d+) manifest ([0-9a-f]{12}) body ([0-9a-f]{12})")


def page_body_sha(lines: List[str]) -> str:
    """The 12-hex hash a page footer carries: the page's lines between header and footer, joined by newlines."""
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]


def page_header(k: int, n: int, sha12: str) -> str:
    """The line that opens page k of n of manifest sha12's brief."""
    return f"{PAGE_HEAD} {k} of {n} manifest {sha12}"


def page_footer(k: int, n: int, sha12: str, body: List[str]) -> str:
    """The line that closes page k of n: the manifest and the hash of `body`, the lines between the markers."""
    return f"{PAGE_END} {k} of {n} manifest {sha12} body {page_body_sha(body)}"


def footer_hash(page: str) -> Optional[str]:
    """The body hash a served page's footer (its last line) carries, or None."""
    lines = page.rstrip("\n").splitlines()
    mt = BRIEF_END_RE.fullmatch(lines[-1].strip()) if lines else None
    return mt.group(4) if mt else None


def pages_seen(text: str, sha12: str) -> Dict[int, dict]:
    """{k: {"total": N, "body_ok": bool, "hash": footer hash}} for every page of this manifest's brief whose header
    and footer both stand as whole lines in `text`, the footer after its header with no other header between them.
    `body_ok` is whether the lines between them hash to the footer's value; whether that value is the page the tool
    served is the caller's check against the frozen brief. A page seen twice keeps its best reading."""
    lines = text.splitlines()
    out: Dict[int, dict] = {}
    head: Optional[Tuple[int, int, int]] = None
    for i, raw in enumerate(lines):
        line = raw.strip()
        mh = BRIEF_PAGE_RE.fullmatch(line)
        if mh and mh.group(3) == sha12:
            k, n = int(mh.group(1)), int(mh.group(2))
            head = (k, n, i) if 1 <= k <= n else None        # a `0 of 0` or `3 of 2` header is no page
            continue
        me = BRIEF_END_RE.fullmatch(line)
        if not (me and head and me.group(3) == sha12 and (int(me.group(1)), int(me.group(2))) == head[:2]):
            continue
        k, n, start = head
        ok = page_body_sha(lines[start + 1:i]) == me.group(4)
        if k not in out or (ok and not out[k]["body_ok"]):
            out[k] = {"total": n, "body_ok": ok, "hash": me.group(4)}
        head = None
    return out


def page_totals(text: str, sha12: str) -> Set[int]:
    """The page totals N the headers in `text` name for this manifest (diagnosis of a brief with no frozen record)."""
    return {int(mt.group(2)) for line in text.splitlines()
            for mt in [BRIEF_PAGE_RE.fullmatch(line.strip())] if mt and mt.group(3) == sha12}


def invocation_re(verb: str, sha12: str) -> "re.Pattern[str]":
    """The verb and its manifest flag in one simple command: `<verb> ... --manifest <sha12>`, quoted or not, with a
    bounded gap (linear on a long command). `invokes` adds that the command names `evidence.py`."""
    return re.compile(r"(?<![\w-])" + re.escape(verb) + r"\b[^|;&\n]{0,512}?--manifest(?:=|\s+)['\"]?"
                      + re.escape(sha12) + r"(?![0-9a-f])")


def invokes(command: str, verb: str, sha12: str) -> bool:
    """Whether a Bash command ran `evidence.py <verb> --manifest <sha12>`, whatever path (a shell variable for the
    script included), interpreter flags, quoting, redirect, pipe or neighbouring command surround it (plan 0005 A2).
    What its output carries is the proof, never this match."""
    return "evidence.py" in command and invocation_re(verb, sha12).search(command) is not None


def recheck_command(sha12: str) -> str:
    """The canonical command for the witness's Step 0; ingest judges the RA2-RECHECK line in the output of any Bash
    command that invokes it (plan 0005 A2)."""
    return f"python3 {SCRIPT} recheck --manifest {sha12}"


def prompt_key(text: str) -> str:
    """The one normalisation of a witness prompt used wherever two prompts are compared (the exact-render
    check and the sibling scan): trailing newlines only. Two paths with different normalisations let a
    witness spawned with the render plus a newline pass the render check yet hide from its siblings."""
    return (text or "").rstrip("\n")


def render_prompt(m: dict) -> str:
    """The exact three-line witness prompt (plan section 3, Witness brief); ingest requires the
    witness's first prompt to be exactly this render."""
    sha12 = m["sha"][:12]
    return (f"{PROMPT_HEAD} notebook={m['notebook']} manifest={sha12} nonce={m['nonce']} role={m['role']}\n"
            f"Run: {brief_command(sha12)}\n"
            "Follow it exactly. Your final message must be only the verdict JSON it specifies.")


def parse_prompt(text: str) -> Optional[dict]:
    """{notebook, manifest (12 hex), nonce, role} from the first line of a witness prompt, or None when the
    line is not an RA2-WITNESS brief header. The exact-render check is the manifest's (`render_prompt`)."""
    first = (text or "").splitlines()[0].strip() if (text or "").strip() else ""
    m = PROMPT_RE.fullmatch(first)
    if not m:
        return None
    return {"notebook": m.group(1), "manifest": m.group(2), "nonce": m.group(3), "role": m.group(4)}


def recheck_line(sha12: str, result: str, items: int, head: Optional[str]) -> str:
    """The first line `recheck --manifest` prints; the recorder requires it in the witness's transcript."""
    return f"{RECHECK_HEAD} manifest={sha12} result={result} items={items} registry={str(head)[:12]}"


# ----- the flow block


def default_flow() -> dict:
    """The round / manifest / verdict control state. A Phase B registry has none; it reads as this
    empty state, which verify_integrity accepts only while no flow event exists. Keys added after
    Phase C (`territory`, `phases`, plan 0006's `jobs`) are read with defaults, so a Phase C flow block loads
    unchanged; `canonical_hash(default_flow())` is what a registry with no flow event is held to, so nothing is
    ever added here."""
    return {"rounds": {}, "open_round": None, "manifests": {}, "verdicts": {}, "counters": {"R": 0, "V": 0},
            "remediation": None, "escalations": [], "exit_fails": {}, "reopened": {}}


def id_order(iid: str) -> Tuple[str, int]:
    """Sort key for item ids: by prefix letter, then numerically."""
    return iid[:1], int(iid[1:]) if iid[1:].isdigit() else 0


def next_id(flow: dict, prefix: str) -> str:
    """The next R/V/E id from the flow block's own counters."""
    counters = flow.setdefault("counters", {})
    counters[prefix] = int(counters.get(prefix, 0)) + 1
    return f"{prefix}{counters[prefix]}"


def outstanding(flow: dict) -> Dict[str, dict]:
    """Manifest records still waiting for their verdict, by sha."""
    return {sha: rec for sha, rec in flow["manifests"].items() if rec["status"] == OUTSTANDING}


def failed(flow: dict) -> Dict[str, dict]:
    """The remediation FAIL set ({item id: {verdict, hash, reason, severity}}), empty when none is open."""
    return (flow.get("remediation") or {}).get("failed", {})


def contested(flow: dict) -> Dict[str, dict]:
    """The CONTESTED items awaiting a tiebreak ({item id: {verdict, hash, content_hash, grade, reason, prior, phase,
    round}}), plan 0003 D2; empty when none."""
    return flow.get("contested") or {}


def searches(flow: dict) -> List[dict]:
    """Every logged `evidence.py search` (plan 0003 C3: {id S<n>, phrase, sids|all, roles, full_scope, hits, at}), in log
    order; a flow from before Phase C has none."""
    return list(flow.get("searches") or [])


SEARCH_FIELDS = {"phrase": str, "sids": (list, str), "roles": list, "full_scope": bool, "window": int,
                 "testability": str, "hits": int, "sources_with_hits": int, "sources_searched": int}


def search_record(phrase: str, sid: Optional[str], roles: Tuple[str, ...], result: et.SearchResult,
                  full_scope: bool) -> dict:
    """The flow block's record of one `evidence.py search` (T-0003-c-R1), before `Registry.log_search` adds its id
    and time. `sids` is `[sid]` or "all" (T-0003-c-13 would make it always a list)."""
    totals = result.totals()["all"]
    return {"phrase": phrase, "sids": [sid] if sid else "all", "roles": list(roles), "full_scope": full_scope,
            "window": result.window, "testability": str(result.testability), "hits": totals["hits"],
            "sources_with_hits": totals["sources"], "sources_searched": result.sources_searched}


def search_problem(record: object) -> Optional[str]:
    """Why a search record is not the shape `search_record` builds, or None."""
    if not isinstance(record, dict) or set(record) != set(SEARCH_FIELDS):
        return f"a search record carries exactly {sorted(SEARCH_FIELDS)}"
    bad = [k for k, t in SEARCH_FIELDS.items() if _wrong_type(record[k], t)]
    if bad:
        return f"search record fields of the wrong type: {bad}"
    return _search_value_problem(record)


def _search_value_problem(record: dict) -> Optional[str]:
    """The value rules of a well-typed search record (pyreview Phase B: `absence_note_problem` trusts `full_scope`)."""
    sids, roles = record["sids"], record["roles"]
    if not record["phrase"].strip() or (isinstance(sids, str) and sids != "all") \
            or (isinstance(sids, list) and (not sids or not all(isinstance(x, str) for x in sids))):
        return "a search record needs a phrase, and sids is a non-empty list of source ids or \"all\""
    if record["full_scope"] and sids != "all":
        return "a full-scope search searched every source (sids \"all\")"
    if not roles or not all(isinstance(x, str) for x in roles):
        return "a search record names the roles it searched"
    if any(record[k] < 0 for k in ("window", "hits", "sources_with_hits", "sources_searched")):
        return "a search record's counts are never negative"
    return None


def _wrong_type(value: object, t: object) -> bool:
    return not isinstance(value, t) or (t is int and isinstance(value, bool))


def find_search(flow: dict, sid: str) -> Optional[dict]:
    """The logged search with this S<n> id, or None."""
    return next((s for s in searches(flow) if s.get("id") == sid), None)


def drop_failed(flow: dict, ids: Iterable[str]) -> bool:
    """Remove ids from the remediation FAIL set; an emptied remediation closes (the one place that rule is written,
    pyreview Phase A P12-R8). Returns whether the remediation closed."""
    rem = flow.get("remediation")
    if not rem:
        return False
    for iid in ids:
        rem["failed"].pop(iid, None)
    if rem["failed"]:
        return False
    flow["remediation"] = None
    return True


def verdicts_in_order(flow: dict) -> List[Tuple[str, dict]]:
    """(id, verdict) pairs in ingest order (V1, V2, ...)."""
    return sorted(flow["verdicts"].items(), key=lambda kv: id_order(kv[0]))


def item_outcomes(flow: dict, iid: str) -> List[Tuple[str, dict]]:
    """(verdict id, outcome) for every ingested verdict that judged item iid, in verdict order (pyreview Phase C: the
    one per-item verdict scan; `prior_passes`, `lineage_fails` and the lint's predecessor echo filter it)."""
    return [(vid, o) for vid, v in verdicts_in_order(flow) if (o := (v.get("outcomes") or {}).get(iid))]


def round_cycles(flow: dict, n: Optional[int]) -> int:
    """How many in-round cycles (remediation, tiebreak and residue builds) round n has taken (plan 0003 A9)."""
    rnd = flow.get("rounds", {}).get(str(n)) if n is not None else None
    return int((rnd or {}).get("cycles") or 0)


def last_continue_at(flow: dict) -> str:
    """The `resolved_at` of the latest escalation the user resolved `continue`, or "" (plan 0006 K, G7 E3): a continue is
    the user's decision to try the blocked step again, so a refused streak counts only what was ingested after it."""
    return max((str(e.get("resolved_at") or "") for e in flow.get("escalations", [])
                if e.get("status") == ESC_RESOLVED and e.get("decision") == "continue"), default="")


def open_escalations(flow: dict) -> List[dict]:
    """The escalations still OPEN (any one pauses the registry)."""
    return [e for e in flow.get("escalations", []) if e.get("status") == ESC_OPEN]


def died(rec: dict) -> List[dict]:
    """The witnesses recorded as dead on a manifest record (plan 0004 A4: INFRA_STOP, or released by a STEER): they
    are not the manifest's verdict, and the manifest stays OUTSTANDING for a retry with the same prompt."""
    return list(rec.get("died") or [])


def died_agents(rec: dict) -> Set[str]:
    """The agent ids recorded as dead on a manifest record."""
    return {str(d.get("agent")) for d in died(rec)}


def record_death(rec: dict, *, agent: str, by: str, cause: str, error: str, briefed: bool,
                 started: Optional[str] = None, subagent_tokens: Optional[int] = None,
                 transcript_sha256: Optional[str] = None, model_observed: Optional[str] = None) -> dict:
    """Append one death to a manifest record: the one shape both writers use (ingest's INFRA_STOP and a STEER's
    release-witness). `briefed` is whether the witness had begun judging (a successful `brief` call, or unknown for a
    released transcript, recorded as True): it counts as a run, and its manifest is never voided."""
    entry = {"agent": agent, "at": now(), "started": started, "by": by, "cause": cause, "error": str(error)[:300],
             "briefed": bool(briefed), "subagent_tokens": subagent_tokens, "transcript_sha256": transcript_sha256,
             "model_observed": model_observed}
    rec.setdefault("died", []).append(entry)
    return entry


def death_cause(d: dict) -> str:
    """A death's cause; an entry written before the field existed is an infrastructure stop."""
    return str(d.get("cause") or DEATH_INFRA)


def find_escalation(flow: dict, eid: str) -> Optional[dict]:
    """The escalation record with this id, or None."""
    return next((e for e in flow.get("escalations", []) if e.get("id") == eid), None)


def exit_fails(flow: dict, phase: str) -> int:
    """The phase's consecutive exit-FAIL streak."""
    return int((flow.get("exit_fails") or {}).get(phase, 0))


def proposals(t: Optional[dict]) -> Dict[str, dict]:
    """A territory version's recorded locating proposals, by label."""
    return dict((t or {}).get("proposals") or {})


def is_sample(m: dict) -> bool:
    """Whether a manifest is a round's calibration sample (plan 0003 B2): non-blocking, one per round, cycle 0."""
    return m.get("role") == Role.ROUND and bool(m.get("sample"))


Scope = Dict[str, Dict[str, str]]       # a manifest scope: {scope key: {item id: hash}}


def empty_scope() -> Scope:
    return {key: {} for _, key in SCOPE_KEYS}


def scope_ids(scope: Scope) -> Set[str]:
    return {iid for part in scope.values() for iid in part}


def scope_items(m: dict) -> Iterator[Tuple[str, str, str]]:
    """(kind, id, hash) for every scoped item of a manifest, in brief order."""
    for kind, key in SCOPE_KEYS:
        for iid, h in m["scope"].get(key, {}).items():
            yield kind, iid, h


def verdict_by_agent(flow: dict, agent_id: str) -> Optional[dict]:
    """The verdict ingested from this agent's transcript, or None (one ingest per agent)."""
    return next((v for v in flow["verdicts"].values() if v.get("agent") == agent_id), None)


# ----- jobs (plan 0006): the data twin of a verdict, one per worker run


def jobs(flow: dict) -> Dict[str, dict]:
    """Every ingested worker job by id (`J<n>`); a flow from before plan 0006 has none."""
    return flow.get("jobs") or {}


def jobs_in_order(flow: dict) -> List[Tuple[str, dict]]:
    """(id, job) pairs in ingest order (J1, J2, ...)."""
    return sorted(jobs(flow).items(), key=lambda kv: id_order(kv[0]))


def job_by_agent(flow: dict, agent_id: str) -> Optional[dict]:
    """The job ingested from this agent's transcript, or None (one ingest per agent, verdict or job)."""
    return next((j for j in jobs(flow).values() if j.get("agent") == agent_id), None)


def run_by_agent(flow: dict, agent_id: str) -> Optional[dict]:
    """Whatever this agent's stop was ingested as, a verdict or a job, or None: the one check every ingest path makes
    before it reads a transcript twice."""
    return verdict_by_agent(flow, agent_id) or job_by_agent(flow, agent_id)


def latest_verdict(flow: dict) -> Optional[dict]:
    """The highest-numbered ingested verdict, or None."""
    vs = flow["verdicts"]
    return vs[max(vs, key=lambda vid: int(vid[1:]))] if vs else None


def mark_reopened(flow: dict, cid: str, problems: List[str]) -> None:
    """Record that a corpus recheck reopened a claim (cleared again by a later PASS or FAIL on it)."""
    flow.setdefault("reopened", {})[cid] = {"at": now(), "problems": list(problems)}


def territory(flow: dict, phase: str) -> Optional[dict]:
    """The frozen territory of a phase ({version, threads: {label: thread}, sha, frozen_at, by}), or None
    before exit verdict #1."""
    return (flow.get("territory") or {}).get(phase)


def threads_to_chase(t: Optional[dict]) -> List[str]:
    """The threads a judging exit cannot pass (T-0002-f-11): OPEN ones, and COVERED / BOUNDARY ones with no
    backing (a status no witness can check). A BOUNDARY thread the user pinned stands on that decision."""
    return sorted(label for label, th in (t["threads"] if t else {}).items()
                  if th["status"] == ThreadStatus.OPEN or not (th.get("backing") or th.get("pinned_by")))


def thread_backing(th: dict) -> List[str]:
    """The items one thread rests on: its COVERED claims, or its BOUNDARY lead and that lead's absence claim. The one
    walk over a backing record (pyreview Phase B A6): the EXIT scope and its locked context both come from it."""
    b = th.get("backing") or {}
    return list(b.get("claims") or []) + [x for x in (b.get("lead"), b.get("claim")) if x]


def backing_ids(t: Optional[dict]) -> List[str]:
    """Every item a frozen territory's threads rest on: COVERED claims, BOUNDARY leads and their absence claims."""
    return sorted({iid for th in (t["threads"] if t else {}).values() for iid in thread_backing(th)}, key=id_order)


def round_builds(flow: dict, n: int) -> List[dict]:
    """Round n's ROUND manifest records that a witness may judge or has judged (not VOID), samples and full builds."""
    return [rec for rec in flow["manifests"].values()
            if rec["manifest"].get("role") == Role.ROUND and rec["manifest"].get("round") == n and rec["status"] != VOID]


def sample_manifests(flow: dict) -> List[Tuple[str, dict]]:
    """(sha, record) of every round's calibration sample manifest (plan 0003 B2), VOID ones included, in round order."""
    return sorted(((sha, rec) for sha, rec in flow["manifests"].items() if is_sample(rec["manifest"])),
                  key=lambda kv: (kv[1]["manifest"].get("round") or 0, kv[0]))


def phase_record(flow: dict, phase: str) -> dict:
    """A phase's control record ({status, closed: {...}} or an OPEN default)."""
    return (flow.get("phases") or {}).get(phase) or {"status": PHASE_OPEN}


def phase_closed(flow: dict, phase: str) -> bool:
    """Whether the phase is CLOSED (by exit or by decision)."""
    return phase_record(flow, phase).get("status") == PHASE_CLOSED


def certificate_stands(data: dict, items_sha: str) -> bool:
    """Whether the registry's completeness certificate (an ingested CRITIC PASS) still describes this
    registry: the items it judged are unchanged (`items_sha`) and no phase that has a round is OPEN. A later
    unlock, edit or reopen leaves the block in place but the certificate no longer stands."""
    flow = data.get("flow") or {}
    cert = flow.get("completeness_certified")
    if not isinstance(cert, dict) or cert.get("items_sha") != items_sha:
        return False
    phases = {r["phase"] for r in flow.get("rounds", {}).values()}
    return not any(not phase_closed(flow, p) for p in phases)
