#!/usr/bin/env python3
"""evidence_store.py -- the per-notebook evidence registry (plan 0002 Phase B; Phase C split).

`observability/evidence/<notebook>/evidence-registry.json` is the single source of truth for claims,
findings and leads. Every item carries a content hash over its canonical payload (`evidence_schema`),
a `lock` slot (Phase C) and an append-only `history`. Every mutation appends an event to a hash chain
(`events`, `head`), so an edit made outside the tool is detected at the next load.

ABSENT and FABRICATED need a stored full-corpus absence record; FABRICATED also needs the named
source present in the corpus (name-word check). Claims are prepared (validated against the corpus,
quotes extracted) in `evidence_prepare`; this module only commits and mutates them.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import sys
import unicodedata
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import evidence_lint as lint
from evidence_corpus import Corpus
from evidence_flow_state import (PHASE_CLOSED, PHASE_OPEN, PROBE_KINDS, REOPEN_LOCK_RELEASE,
                                 default_flow, find_search, id_order,
                                 next_id, open_escalations, outstanding, search_problem)
from evidence_io import REGISTRY_NAME, Refused, Usage, atomic_write_json, canonical_hash, locked, now, read_json
from evidence_schema import (ABSENCE_GRADES, HASH_V, ID_RE, INFERENCE_GRADES, ITEM_KINDS,  # noqa: F401 (re-exported)
                             ITEM_MAPS, KIND_OF_KEY, LEGACY_HASH_V, PREMISE_KINDS, SEGMENT_GRADES, SEGMENT_KINDS,
                             STATUS_ACTIVE, STATUS_RETIRED, AbsenceResult, ClaimKind, EVAL_FIELDS, EVAL_TEXT_FIELDS, FindingKind, FindingTier,
                             Grade, HitDisposition, LeadDisposition, absence_result, ask_hash, claim_content_hash,
                             claim_hash, finding_hash, is_locked, lead_hash, premise_ref_hash)

LOCK_NAME = ".evidence-registry.lock"
REGISTRY_SCHEMA = 1
PIN_EVENTS = ("init", "source-set-role", "source-set-group", "corpus-recheck")   # the events that (re)pin the corpus
LOCK_EVENTS = ("lock", "unlock")     # the only events that set an item's `lock` (T-0002-b-10)
GradeChange = Tuple[Optional[str], Optional[str]]     # (grade before, grade after) of one claim mutation


# --------------------------------------------------------------------------- the registry


def registry_path(root: Path) -> Path:
    return root / REGISTRY_NAME


def unidata_version() -> str:
    """The Unicode version this interpreter's `unicodedata` tables carry (3.9: 13.0.0; 3.13: 15.1.0; 3.14: 16.0.0)."""
    return str(unicodedata.unidata_version)


def unidata_mismatch(data: dict) -> Optional[str]:
    """The one line that names an interpreter mismatch (plan 0006 J, A-13), or None: `evidence_text.fold_char` folds by
    NFKC and category, so a registry written under one Unicode version can hash a rare character differently under
    another, and an integrity failure then names the cause instead of looking like an edit outside the tool."""
    stored = data.get("unidata_version")
    if stored and str(stored) != unidata_version():
        return (f"this registry was written under Unicode {stored} and this interpreter ({sys.executable}) carries "
                f"{unidata_version()}; a rare character can hash differently (plan 0006 A-13): run the tools with the "
                "interpreter the registry was created under")
    return None


class Registry:
    """The registry document plus the operations that mutate it. Construct through `create`
    (init) or `load`; mutate inside `evidence_gate.transaction` (T-0003-c-R1: the one write path, which takes the file
    lock, preflights, saves and projects the gate); `open_registry(write=True)` is that path's primitive."""

    def __init__(self, root: Path, data: dict):
        self.root = root
        self.data = data
        # A Phase B registry predates asks and flow: both read as empty, and integrity holds them to it.
        data.setdefault("asks", {})
        data.setdefault("flow", default_flow())
        # The hash contract this registry's items were written under (plan 0003 A2): a registry with no `hash_v`
        # field is v2 and is read, and if mutated re-hashed, under v2 rules; it is never migrated. Bound into the
        # chain by the init event (verify_integrity).
        self.hash_v = int(data.get("hash_v") or LEGACY_HASH_V)
        self._flow_sha = canonical_hash(self.data["flow"])     # what the chain last recorded (see flow_event)
        self.integrity_problems: Optional[List[str]] = None    # set by load(); None until verified
        self.discarded = False                                 # set by discard(): the block writes nothing
        self._loaded_head = data.get("head")

    # ----- lifecycle

    @classmethod
    def create(cls, root: Path, corpus: Corpus) -> Registry:
        """A new registry pinned to the corpus beside it; refuses when one exists (never re-initialized)."""
        path = registry_path(root)
        if path.exists():
            raise Refused(f"{path} exists; a registry is never re-initialized (retire items instead)")
        if corpus.root.resolve() != root.resolve():
            raise Refused("the registry must live beside its corpus manifest")
        data = {
            "schema": REGISTRY_SCHEMA, "hash_v": HASH_V, "notebook": corpus.manifest.get("notebook"),
            "unidata_version": unidata_version(),      # plan 0006 J (A-13): the Unicode tables the hashes fold under
            "created_at": now(), "updated_at": now(), "corpus": {}, "counters": {"C": 0, "F": 0, "L": 0, "A": 0},
            "claims": {}, "findings": {}, "leads": {}, "asks": {}, "flow": default_flow(), "events": [], "head": None,
        }
        reg = cls(root, data)
        reg.pin_corpus(corpus)
        reg.pin_event("init", notebook=data["notebook"], hash_v=HASH_V)
        reg.integrity_problems = []
        return reg

    @classmethod
    def load(cls, root: Path) -> Registry:
        """Load and verify (chain, item hashes and locks, corpus pin, flow block, counters); any problem
        is a refusal."""
        path = registry_path(root)
        if not path.is_file():
            raise Refused(f"no registry at {path}; run `evidence.py init` first")
        data = read_json(path, "registry")
        if not isinstance(data, dict) or data.get("schema") != REGISTRY_SCHEMA:
            raise Refused(f"{path} is not a schema-{REGISTRY_SCHEMA} registry")
        for key in ("corpus", "counters", "claims", "findings", "leads", "events"):
            if not isinstance(data.get(key), (dict, list)):
                raise Refused(f"{path} is malformed: missing {key}")
        reg = cls(root, data)
        if not isinstance(data["asks"], dict) or not isinstance(data["flow"], dict):
            raise Refused(f"{path} is malformed: asks or flow is not an object")
        mismatch = unidata_mismatch(data)
        if mismatch:
            print(f"WARNING: {mismatch}", file=sys.stderr)
        problems = reg.verify_integrity()
        if problems:
            raise Refused(f"{path} fails integrity ({len(problems)} problem(s); edited outside the tool?): "
                          + "; ".join(problems[:5]) + (f". {mismatch}" if mismatch else ""))
        reg.integrity_problems = problems
        return reg

    def discard(self) -> None:
        """Inside a gate transaction (or `open_registry`): write nothing when the block ends, and run no `after_save`
        (an all-or-none import whose rows failed). Refused once the block has appended to the chain or moved the flow
        block (pyreview Phase B: a future caller with side effects must fail loudly, never drop them quietly)."""
        if self.data.get("head") != self._loaded_head or canonical_hash(self.data["flow"]) != self._flow_sha:
            raise RuntimeError("discard after a mutation; the command is wrong, nothing was written")
        self.discarded = True

    def save(self) -> None:
        """Write the registry. A flow block changed since its last flow_event would fail integrity at the
        next load with a misleading "edited outside the tool" message, so it is refused here instead."""
        if canonical_hash(self.data["flow"]) != self._flow_sha:
            raise RuntimeError("flow state mutated without a flow_event; the command is wrong, nothing was written")
        self.data["updated_at"] = now()
        # Compact: the chain forbids hand edits anyway, and indent=2 is 4x the dump time at 2,000 claims.
        atomic_write_json(registry_path(self.root), self.data, indent=None)

    # ----- corpus binding

    def pin_corpus(self, corpus: Corpus) -> None:
        m = corpus.manifest
        self.data["corpus"] = {
            "manifest_sha256": corpus.manifest_sha256, "content_sha": m.get("content_sha"),
            "stable_content_sha": m.get("stable_content_sha"), "version": m.get("corpus_version"),
            "count": len(corpus.by_sid), "roles": corpus.roles(),
            "groups": {sid: corpus.group(sid) for sid in corpus.by_sid}, "pinned_at": now(),
        }

    @property
    def corpus_pin(self) -> dict:
        return self.data["corpus"]

    def check_corpus(self, corpus: Corpus) -> None:
        """Refuse when the corpus on disk is not the one the registry was pinned to. Roles and groups
        change only through `source set-role|set-group`, which re-pin."""
        pin = self.corpus_pin
        if corpus.manifest_sha256 != pin.get("manifest_sha256"):
            m = corpus.manifest
            if m.get("content_sha") != pin.get("content_sha") or m.get("stable_content_sha") != pin.get("stable_content_sha"):
                raise Refused("corpus content drifted since the registry pinned it (content sha differs); "
                              "`evidence.py recheck corpus` is the only way forward")
            raise Refused("corpus manifest differs from the registry pin although content is unchanged "
                          "(roles, groups or metadata edited by hand); use `source set-role|set-group`")

    def corpus_drift(self, corpus: Corpus) -> Optional[str]:
        try:
            self.check_corpus(corpus)
        except Refused as exc:
            return str(exc)
        return None

    def group_of(self, sid: Optional[str]) -> Optional[str]:
        if sid is None:
            return None
        return self.corpus_pin.get("groups", {}).get(sid, sid)

    # ----- ids, events, integrity

    def next_id(self, prefix: str) -> str:
        """The next C/F/L id; refuses rather than overwrite when a lowered counter would reuse one."""
        self.data["counters"][prefix] = int(self.data["counters"].get(prefix, 0)) + 1
        new_id = f"{prefix}{self.data['counters'][prefix]}"
        if new_id in self.data[ITEM_MAPS[prefix]]:
            raise Refused(f"id {new_id} already exists; the {prefix} counter is behind the items (edited registry)")
        return new_id

    def event(self, op: str, **detail: object) -> dict:
        """Append one event to the hash chain: sha over {seq, at, op, detail, prev}."""
        ev = {"seq": len(self.data["events"]) + 1, "at": now(), "op": op, "detail": detail,
              "prev": self.data.get("head")}
        ev["sha"] = canonical_hash(ev)
        self.data["events"].append(ev)
        self.data["head"] = ev["sha"]
        return ev

    def pin_event(self, op: str, **detail: object) -> dict:
        """An event that binds the current corpus pin (manifest sha and a hash over the whole pin,
        roles and groups included) into the chain, so a hand-edited pin is detected at load."""
        return self.event(op, manifest_sha256=self.corpus_pin.get("manifest_sha256"),
                          pin_sha=canonical_hash(self.corpus_pin), **detail)

    def verify_chain(self) -> List[str]:
        problems = []
        prev = None
        for i, ev in enumerate(self.data["events"], 1):
            body = {k: v for k, v in ev.items() if k != "sha"}
            if ev.get("seq") != i:
                problems.append(f"event {i} has seq {ev.get('seq')}")
            if ev.get("prev") != prev:
                problems.append(f"event {i} prev does not chain")
            if canonical_hash(body) != ev.get("sha"):
                problems.append(f"event {i} sha mismatch")
            prev = ev.get("sha")
        if self.data.get("head") != prev:
            problems.append("head does not match the last event")
        return problems

    def flow_event(self, op: str, **detail: object) -> dict:
        """An event that binds the whole flow block (rounds, manifests, verdicts, remediation,
        escalations) into the chain, so a hand-edited round state or a deleted escalation is caught."""
        self._flow_sha = canonical_hash(self.flow)
        return self.event(op, flow_sha=self._flow_sha, **detail)

    def _item_hash(self, kind: str, item: dict) -> str:
        if kind == "claim":
            return claim_hash(item, self.hash_v)
        if kind == "finding":
            return finding_hash(item, self.claims, self.hash_v)
        if kind == "ask":
            return ask_hash(item, self.hash_v)
        return lead_hash(item, self.hash_v)

    def claim_hash(self, c: dict) -> str:
        """A claim's full hash under this registry's contract."""
        return claim_hash(c, self.hash_v)

    def content_hash(self, kind: str, item: dict) -> str:
        """The content half of the CONTESTED key (plan 0003 D2): a claim's payload without grade and premises;
        every other kind's full hash (a lead's disposition and a finding's Merkle are its content)."""
        return claim_content_hash(item, self.hash_v) if kind == "claim" else self._item_hash(kind, item)

    def premise_ref(self, c: dict) -> str:
        """What a dependent stores for premise `c` under this registry's contract."""
        return premise_ref_hash(c, self.hash_v)

    def _chain_records(self) -> Tuple[Dict[str, str], Dict[str, object], Optional[dict], Optional[str],
                                      Dict[str, object], Dict[str, object]]:
        """Replay the chain: the latest hash and lock each item's events recorded, the last pin event's
        detail, the last flow sha, the latest `premise_moved` flag each claim's events recorded (plan 0003
        A3; pyreview Phase A Security-Ops: a flag outside the hash is bound to the chain like a lock), and who recorded
        each ask's latest eval (`by`; plan 0006: provenance outside the hash, bound to the chain the same way)."""
        latest: Dict[str, str] = {}
        locks: Dict[str, object] = {}
        flags: Dict[str, object] = {}
        eval_by: Dict[str, object] = {}
        last_pin: Optional[dict] = None
        flow_sha: Optional[str] = None
        for ev in self.data["events"]:
            d = ev.get("detail") or {}
            if isinstance(d.get("id"), str) and isinstance(d.get("hash"), str):
                latest[d["id"]] = d["hash"]
            for extra in d.get("rehashed") or []:
                if isinstance(extra, list) and len(extra) == 2:
                    latest[extra[0]] = extra[1]
            if ev.get("op") in LOCK_EVENTS and isinstance(d.get("id"), str):
                locks[d["id"]] = d.get("lock")
            if isinstance(d.get("premise_moved"), dict):
                flags.update(d["premise_moved"])
            if ev.get("op") == "ask-eval" and isinstance(d.get("id"), str):
                eval_by[d["id"]] = d.get("by")
            if ev.get("op") in PIN_EVENTS:
                last_pin = d
            if "flow_sha" in d:
                flow_sha = d["flow_sha"]
        return latest, locks, last_pin, flow_sha, flags, eval_by

    def _item_problems(self, latest: Dict[str, str], locks: Dict[str, object], flags: Dict[str, object],
                       eval_by: Dict[str, object]) -> List[str]:
        """Every item hash recomputes and equals the one its latest event recorded; every lock equals the one its
        latest lock/unlock event recorded; every claim's `premise_moved` flag equals the one its latest event recorded
        (absent and None are the same flag); every ask's `eval.by` equals the one its latest ask-eval event recorded
        (so an eval cannot be re-attributed to a worker by editing one field: pyreview 0006 A THREAT-3)."""
        problems = []
        for kind, key in ITEM_KINDS:
            for iid, item in self.data[key].items():
                if self._item_hash(kind, item) != item.get("hash"):
                    problems.append(f"{kind} {iid} hash does not recompute")
                if latest.get(iid) != item.get("hash"):
                    problems.append(f"{kind} {iid} hash is not the one the event chain recorded")
                if item.get("lock") != locks.get(iid):
                    problems.append(f"{kind} {iid} lock is not the one the event chain recorded")
                if kind == "claim" and (item.get("premise_moved") or None) != (flags.get(iid) or None):
                    problems.append(f"claim {iid} premise_moved is not the one the event chain recorded")
                if kind == "ask" and item.get("eval") and ((item["eval"].get("by") or None) != (eval_by.get(iid) or None)):
                    problems.append(f"ask {iid} eval.by is not the one the event chain recorded")
        return problems

    def verify_integrity(self) -> List[str]:
        """Chain intact; the hash contract is the init event's; every item hash, lock and premise_moved flag is the
        one its latest event recorded (an item edited without an event, a fabricated lock or a deleted flag is
        caught); the corpus pin and the flow block equal the ones the last pin and flow events recorded; no counter
        is behind its ids."""
        problems = self.verify_chain()
        latest, locks, last_pin, flow_sha, flags, eval_by = self._chain_records()
        contract = self._hash_v_problem()
        if contract:
            problems.append(contract)
        problems += self._item_problems(latest, locks, flags, eval_by)
        pin = self.corpus_pin
        if last_pin is None:
            problems.append("no pin event in the chain")
        elif (last_pin.get("manifest_sha256") != pin.get("manifest_sha256")
                or last_pin.get("pin_sha") != canonical_hash(pin)):
            problems.append("corpus pin (manifest sha, roles, groups) is not the one the event chain recorded")
        expected_flow = flow_sha if flow_sha is not None else canonical_hash(default_flow())
        if canonical_hash(self.flow) != expected_flow:
            problems.append("flow state (rounds, manifests, verdicts, escalations) is not the one the event chain "
                            "recorded")
        for prefix, key in ITEM_MAPS.items():
            ids = [int(i[1:]) for i in self.data[key] if ID_RE.fullmatch(i)]
            if ids and int(self.data["counters"].get(prefix, 0)) < max(ids):
                problems.append(f"counter {prefix} is behind the highest {key} id")
        return problems

    def _hash_v_problem(self) -> Optional[str]:
        """The registry's `hash_v` must be the contract its init event recorded (absent on both sides means v2)."""
        first = (self.data["events"][0].get("detail") or {}) if self.data["events"] else {}
        recorded = int(first.get("hash_v") or LEGACY_HASH_V)
        if recorded == self.hash_v:
            return None
        return f"hash_v {self.hash_v} is not the contract the init event recorded ({recorded})"

    def items_sha(self) -> str:
        """One hash over every item hash: the registry stamp rendered views carry."""
        return canonical_hash({k: v["hash"] for _, key in ITEM_KINDS for k, v in self.data[key].items()})

    def stamp(self) -> dict:
        return {"notebook": self.data.get("notebook"), "head": self.data.get("head"), "items_sha": self.items_sha(),
                "events": len(self.data["events"]), "corpus_stable_sha": self.corpus_pin.get("stable_content_sha"),
                "corpus_version": self.corpus_pin.get("version")}

    # ----- lookups

    @property
    def claims(self) -> Dict[str, dict]:
        return self.data["claims"]

    @property
    def findings(self) -> Dict[str, dict]:
        return self.data["findings"]

    @property
    def leads(self) -> Dict[str, dict]:
        return self.data["leads"]

    @property
    def asks(self) -> Dict[str, dict]:
        return self.data["asks"]

    @property
    def flow(self) -> dict:
        return self.data["flow"]

    def item_map(self, kind: str) -> Dict[str, dict]:
        return self.data[dict(ITEM_KINDS)[kind]]

    def find_item(self, iid: str) -> Tuple[Optional[str], Optional[dict]]:
        """(kind, item) for any item id (C/F/L/A prefix), or (None, None)."""
        key = ITEM_MAPS.get(iid[:1]) if isinstance(iid, str) and iid else None
        if key is None or iid not in self.data[key]:
            return None, None
        return KIND_OF_KEY[key], self.data[key][iid]

    def open_escalations(self) -> List[dict]:
        return open_escalations(self.flow)

    def require_no_escalation(self, ignore: Tuple[str, ...] = ()) -> None:
        """While an escalation is OPEN the phase is paused: every registry mutation refuses until
        the user resolves it (plan section 3, enforcement map: lock dispute). `ignore` names kinds that do not pause this
        one writer (plan 0004 A6: a witness that already ran is ingested while only a BUDGET_ALARM is open)."""
        open_ = [e for e in self.open_escalations() if e["kind"] not in ignore]
        if open_:
            kinds = ", ".join(f"{e['kind']} {e.get('item') or ''}".strip() for e in open_)
            raise Refused(f"the registry is paused by {len(open_)} open escalation(s) ({kinds}); only the user's "
                          "prompted `escalation resolve` lifts it")

    # ----- locks (T-0002-b-10: the lock lives outside the hash and is bound by lock events)

    def set_lock(self, item: dict, lock: Optional[dict], reason: str) -> None:
        """The only writer of an item's `lock`. The event carries the whole lock, so verify_integrity
        refuses a lock that no event recorded. Releasing a lock inside a CLOSED phase reopens that phase:
        the item must be judged again before the phase can close (an actor unlock, a dependency change or
        a corpus recheck reopens it; a witness never does). A lock also records the content hash and grade it
        stands on (plan 0003 D2: the CONTESTED key a later FAIL is compared with)."""
        if lock is not None:
            kind, _ = self.find_item(item["id"])
            lock = dict(lock, locked_content_hash=self.content_hash(kind or "claim", item), locked_grade=item.get("grade"))
        item["lock"] = lock
        item.setdefault("history", []).append({"at": now(), "op": "lock" if lock else "unlock", "before": item["hash"],
                                               "after": item["hash"], "reason": reason})
        self.event("lock" if lock else "unlock", id=item["id"], hash=item["hash"], lock=lock, reason=reason)
        if lock is None:
            self.reopen_phases_for([item["id"]], reason)

    def phases_of(self, ids: List[str]) -> List[str]:
        """The phases the items belong to: a claim's origin phase or its round's phase; a finding's through
        its supports and againsts; an ask's own phase or its round's (pyreview Phase G: without it a FAILed ask was
        named a never-witnessed gap and kept its remediation open). A lead belongs to the phase of the latest round
        that carried it, and to its own round's phase only when no round carried it (plan 0006 H1, G5 row 13: a lead
        carried out of a phase closed by decision was refused by every build of the round that carried it). Latest
        carry wins, not both: with both, a `deferred-chased` release on a carried lead would reopen the closed origin."""
        rounds = {int(k): r["phase"] for k, r in self.flow.get("rounds", {}).items()}
        carried_into: Dict[str, str] = {}
        for k, r in sorted(self.flow.get("rounds", {}).items(), key=lambda kv: int(kv[0])):
            for lid in r.get("carry", []):
                carried_into[lid] = r["phase"]

        def claim_phase(c: dict) -> Optional[str]:
            return (c.get("origin") or {}).get("phase") or rounds.get(c.get("round"))
        out = set()
        for iid in ids:
            kind, item = self.find_item(iid)
            if item is None:
                continue
            if kind == "claim":
                out.add(claim_phase(item))
            elif kind == "finding":
                # Plan 0004 A3: the phase the finding was made in; a finding from before A3 records none and belongs
                # to its supports' and againsts' phases (G1/G2 registries read unchanged).
                if item.get("phase"):
                    out.add(item["phase"])
                else:
                    out |= {claim_phase(self.claims[c]) for c in item.get("supports", []) + item.get("against", [])
                            if c in self.claims}
            elif kind == "lead":
                out.add(carried_into.get(iid) or rounds.get(item.get("round")))
            elif kind == "ask":
                out.add(item.get("phase") or rounds.get(item.get("round")))
        return sorted(p for p in out if p)

    def reopen_phase_record(self, phase: str, entry: dict) -> dict:
        """The one writer of a phase reopen (T-0005-a-R3): the CLOSED record goes back to OPEN keeping its other fields
        (exit requests, earlier closures), `entry` (with its `kind`: `actor` for `phase reopen`, `lock-release` for
        `reopen_phases_for`) becomes the latest reopen and joins the history, and the completeness certificate is voided
        since the registry it described has changed. The caller emits the `phase-reopen` event (one per release)."""
        rec = (self.flow.get("phases") or {}).get(phase) or {}
        entry = dict(entry, was=rec.get("closed"))
        self.flow.setdefault("phases", {})[phase] = dict(rec, status=PHASE_OPEN, closed=None, reopened=entry,
                                                         reopens=list(rec.get("reopens") or []) + [entry])
        if self.flow.get("completeness_certified"):
            self.flow["completeness_certified"] = None
        return self.flow["phases"][phase]

    def reopen_phases_for(self, ids: List[str], reason: str) -> List[str]:
        """Reopen every CLOSED phase an item belongs to (see set_lock) through `reopen_phase_record`, as a
        `lock-release` reopen. Returns the phases reopened."""
        reopened = []
        phases = self.flow.get("phases") or {}
        for phase in self.phases_of(ids):
            if (phases.get(phase) or {}).get("status") != PHASE_CLOSED:
                continue
            self.reopen_phase_record(phase, {"kind": REOPEN_LOCK_RELEASE, "by": reason, "at": now(), "items": list(ids)})
            reopened.append(phase)
        if reopened:
            self.flow_event("phase-reopen", phases=reopened, items=list(ids), reason=reason)
        return reopened

    def _guard_lock(self, item: dict, unlock: bool, reason: str = "actor-unlock",
                    except_build: Optional[str] = None) -> None:
        """A mutation on a locked item needs an explicit unlock; the unlock is recorded first (with `reason`: the
        actor's `--unlock`, or the escalation decision that caused it) and the item re-enters the next scope with
        its new hash. An item in an OUTSTANDING manifest is frozen until its verdict (pyreview Phase B S6: an edit under
        a running witness came back STALE, left the calibration rate and was never judged again); only an escalation
        decision (`reason` other than the actor's, with no `except_build`) moves it, a worker job (`except_build`, plan
        0006) moves it only under its own build's shards, and `manifest void` frees a manifest no witness has run on."""
        self._guard_outstanding(item, reason, except_build)
        if not is_locked(item):
            return
        if not unlock:
            raise Refused(f"{item['id']} is locked (a witness PASSed exactly this content); pass --unlock to change "
                          "it, and it re-enters the next manifest's scope")
        self.set_lock(item, None, reason)

    def _guard_outstanding(self, item: dict, reason: str, except_build: Optional[str] = None) -> None:
        """Refuse a mutation on an item an OUTSTANDING manifest holds. An escalation decision (a `reason` other than the
        actor's and no `except_build`) passes. A worker job passes `except_build`, its own build id (plan 0006; pyreview
        0006 A THREAT-4): the sibling shards of that build are exempt, since the EVAL shard's apply moves the ask's hash
        under the CLAIMS-only shards by design, and every other outstanding manifest still freezes the item."""
        if reason != "actor-unlock" and except_build is None:
            return
        busy = sorted(sha[:12] for sha, rec in outstanding(self.flow).items()
                      if any(item["id"] in part for part in rec["manifest"]["scope"].values())
                      and (except_build is None or rec["manifest"].get("build") != except_build))
        if busy:
            raise Refused(f"{item['id']} is in outstanding manifest(s) {busy}; a witness is judging it. Wait for the verdict, "
                          "or `manifest void SHA --reason ...` while no witness has run on it")

    def _release_stale_locks(self, ids: List[str], reason: str) -> None:
        """Clear the lock of every listed item whose hash moved away from it (a dependency changed)."""
        for iid in dict.fromkeys(ids):
            _, item = self.find_item(iid)
            if item is not None and item.get("lock") and not is_locked(item):
                self.set_lock(item, None, reason)

    def active_claims(self) -> Dict[str, dict]:
        return {k: v for k, v in self.claims.items() if v.get("status") == STATUS_ACTIVE}

    def get_claim(self, cid: str, active: bool = True) -> dict:
        c = self.claims.get(cid)
        if c is None:
            raise Usage(f"no claim {cid}")
        if active and c.get("status") != STATUS_ACTIVE:
            raise Refused(f"claim {cid} is {c.get('status')}; retired items are immutable")
        return c

    def get_finding(self, fid: str) -> dict:
        f = self.findings.get(fid)
        if f is None:
            raise Usage(f"no finding {fid}")
        return f

    def get_lead(self, lid: str) -> dict:
        ld = self.leads.get(lid)
        if ld is None:
            raise Usage(f"no lead {lid}")
        return ld

    # ----- mutation plumbing

    def _record(self, item: dict, op: str, before: Optional[str], kind: str, release_locks: bool = True,
                reset_dependents: bool = True, regrade: Optional[GradeChange] = None, *,
                by: Optional[str] = None) -> List[List[str]]:
        """Recompute the item hash, append history, re-hash dependents, append the event, then clear the
        locks the move left stale. Returns the [id, hash] pairs of dependents whose hash moved. `regrade` is
        the (before, after) grade of a claim-grade op: on v3 it flags the dependents instead of moving them. The
        event records the resulting `premise_moved` flag of the item and of every dependent the cascade flagged or
        cleared, so a flag deleted by hand fails integrity (`_item_problems`). `by` (plan 0006) names the worker job
        whose output this mutation applies (`"worker J3"`); an event with no `by` is the actor's own judgment, which
        `report` counts (R6: counted, never blocked)."""
        item["hash"] = self._item_hash(kind, item)
        entry: Dict[str, object] = {"at": now(), "op": op, "before": before, "after": item["hash"]}
        if by:
            entry["by"] = by
        item.setdefault("history", []).append(entry)
        rehashed, flagged = (self._cascade(item["id"], reset_dependents, regrade) if kind == "claim" and op != "claim-add"
                             else ([], {}))
        detail: Dict[str, object] = {"id": item["id"], "hash": item["hash"], "rehashed": rehashed}
        if kind == "claim":
            detail["premise_moved"] = dict(flagged, **{item["id"]: item.get("premise_moved")})
        if by:
            detail["by"] = by
        self.event(op, **detail)
        if release_locks:
            self._release_stale_locks([iid for iid, _ in rehashed], "dependency-changed")
        return rehashed

    def _cascade(self, cid: str, reset: bool = True, regrade: Optional[GradeChange] = None
                 ) -> Tuple[List[List[str]], Dict[str, object]]:
        """Everything a changed claim moves or flags (T-0002-b-9, plan 0003 D2). An active INFERENCE/SYNTHESIS
        claim resting on it compares the stored premise reference with the premise as it is now:
          * the reference moved (a retire, a reopened recheck, a changed absence or count record; on a v2
            registry any change, its reference being the full hash): the dependent refreshes it, goes back to
            PENDING, re-hashes and loses its lock (transitively; premises always name earlier claims);
          * the reference stands but the premise's GRADE changed (v3 only: a regrade, or the reset to PENDING a
            move above caused): the dependent keeps its hash and lock and is flagged `premise_moved[pid] =
            {from, to, at}` (outside the hash), cleared by `claim affirm` or by a regrade of the dependent.
        Then every finding citing any moved claim re-hashes once (Merkle). `reset=False` (a clean corpus
        recheck) refreshes the references and keeps the grades. Returns (moved [id, hash] pairs, {flagged or cleared
        dependent id: its resulting premise_moved})."""
        moved: List[List[str]] = []
        flagged: Dict[str, object] = {}
        changed = [cid]
        grades: Dict[str, Optional[GradeChange]] = {cid: regrade}
        work = deque([cid])
        while work:
            pid = work.popleft()
            new_ref = self.premise_ref(self.claims[pid])
            change = grades.get(pid)
            for d in self.claims.values():
                hashes = d.get("premise_hashes") or {}
                if d.get("status") != STATUS_ACTIVE or pid not in hashes:
                    continue
                if hashes[pid] != new_ref:
                    before, old_grade = d["hash"], d.get("grade")
                    hashes[pid] = new_ref
                    if reset:
                        d["grade"] = str(Grade.PENDING)
                        if old_grade != Grade.PENDING:
                            grades[d["id"]] = (old_grade, str(Grade.PENDING))
                    d["hash"] = self.claim_hash(d)
                    d.setdefault("history", []).append({"at": now(), "op": "premise-changed", "premise": pid,
                                                        "before": before, "after": d["hash"]})
                    moved.append([d["id"], d["hash"]])
                    changed.append(d["id"])
                    work.append(d["id"])
                elif change and change[0] != change[1]:
                    self._flag_premise_moved(d, pid, change)
                    flagged[d["id"]] = d.get("premise_moved")
        changed_set = set(changed)
        for f in self.findings.values():
            if not (set(f.get("supports", [])) | set(f.get("against", []))) & changed_set:
                continue
            new = finding_hash(f, self.claims, self.hash_v)
            if new != f.get("hash"):
                f.setdefault("history", []).append({"at": now(), "op": "dependency-changed", "before": f.get("hash"),
                                                    "after": new})
                f["hash"] = new
                moved.append([f["id"], new])
        return moved, flagged

    @staticmethod
    def _flag_premise_moved(d: dict, pid: str, change: GradeChange) -> None:
        """Merge one premise grade change into a dependent's `premise_moved` flag: the first `from` is kept
        across a PENDING interlude, so the card reads the whole move (SUPPORTED -> PENDING -> OVERSTATED)."""
        flags = d.setdefault("premise_moved", {})
        prior = flags.get(pid)
        origin = prior["from"] if prior else change[0]
        d.setdefault("history", []).append({"at": now(), "op": "premise-moved", "premise": pid, "from": origin,
                                            "to": change[1], "before": d["hash"], "after": d["hash"]})
        if origin == change[1]:              # the premise is back at the grade the dependent was judged on: no move
            flags.pop(pid, None)
            if not flags:
                d.pop("premise_moved", None)
            return
        flags[pid] = {"from": origin, "to": change[1], "at": now()}

    # ----- claims

    def add_claim(self, prepared: dict, *, by: Optional[str] = None) -> dict:
        """Commit a claim prepared by `prepare_claim`; the only way a claim enters the registry. `by` (plan 0006) names
        the worker job whose CLAIMS row this is."""
        cid = self.next_id("C")
        claim = dict(prepared, id=cid, status=STATUS_ACTIVE, lock=None, history=[], retired=None, created_at=now())
        claim["premise_hashes"] = {p: self.premise_ref(self.claims[p]) for p in claim.get("premises", [])}
        pred = claim.get("lineage", {}).get("predecessors") or []
        for p in pred:
            claim["history"].extend(self.claims[p].get("history", []))      # successors inherit history
        self.claims[cid] = claim
        self._record(claim, "claim-add", None, "claim", by=by)
        return claim

    @staticmethod
    def grade_kind_problem(kind: ClaimKind, grade: Grade) -> Optional[str]:
        """The kind rule a grade breaks (the first three refusals of `grade_claim`, pure), or None: segment grades need
        a quote-bearing kind, inference grades an INFERENCE/SYNTHESIS kind, ABSENT/FABRICATED an ABSENCE kind. A caller
        that must validate before it writes anything (plan 0006: the ASK worker's claim rows) asks here first."""
        if grade in SEGMENT_GRADES and kind not in SEGMENT_KINDS:
            return f"{grade} applies to quote-bearing claims, not to {kind}"
        if grade in INFERENCE_GRADES and kind not in PREMISE_KINDS:
            return f"{grade} applies to INFERENCE/SYNTHESIS claims, not to {kind}"
        if grade in ABSENCE_GRADES and kind != ClaimKind.ABSENCE:
            return f"{grade} applies to ABSENCE claims, not to {kind}"
        return None

    def grade_claim(self, cid: str, grade: Grade, note: Optional[str] = None, unlock: bool = False,
                    searched: Optional[List[str]] = None, *, by: Optional[str] = None) -> dict:
        """Set the grade under the closed vocabulary's kind rules: segment grades need a quote-bearing
        kind, inference grades an INFERENCE/SYNTHESIS kind, ABSENT/FABRICATED an ABSENCE kind with a
        current full-corpus record whose result allows it (FABRICATED also needs the named source
        present); a locked item refuses unless `unlock`. Exit 3 on any rule. A note that claims an absence
        needs `searched` to name a logged full-corpus search (plan 0003 C3) unless the claim's absence record backs it.
        `by` (plan 0006) names the worker job whose grade this is."""
        c = self.get_claim(cid)
        kind = ClaimKind(c["kind"])
        note_rec = self._note(note, searched, bool(c.get("absence"))) if note else None
        problem = self.grade_kind_problem(kind, grade)
        if problem:
            raise Refused(f"{cid}: {problem}")
        if grade in ABSENCE_GRADES:
            absence = c.get("absence")
            if not absence:
                raise Refused(f"{cid} has no stored absence record; run `claim absent {cid}` first")
            if absence.get("result") not in (AbsenceResult.ABSENT, AbsenceResult.HITS_DISPOSED):
                raise Refused(f"{cid} absence result is {absence.get('result')}: hits remain undisposed, the needle "
                              "is not testable, or a hit SUPPORTS the proposition; it cannot be graded "
                              f"{grade}")
            if absence.get("corpus", {}).get("manifest_sha256") != self.corpus_pin.get("manifest_sha256"):
                raise Refused(f"{cid} absence record was run on a different corpus or role map; re-run "
                              "`claim absent`")
            if grade == Grade.FABRICATED and not absence.get("name_words_present"):
                raise Refused(f"FABRICATED needs the named source present in the corpus: run `claim absent {cid} "
                              "--name-word <author>` and the name word must locate")
        self._guard_lock(c, unlock)
        before, old_grade = c["hash"], c.get("grade")
        c["grade"] = str(grade)
        c.pop("premise_moved", None)         # the actor re-judged the dependent: the flag is answered
        if note_rec is not None:
            c.setdefault("notes", []).append(note_rec)
        self._record(c, "claim-grade", before, "claim", regrade=(old_grade, str(grade)), by=by)
        return c

    def _premise_path(self, start: str, target: str) -> List[str]:
        """The premise chain from `start` down to `target` ([start, ..., target]) when start rests on target,
        transitively; [] otherwise. Premises always name earlier claims, so a repremise that would make a claim rest
        on its own dependent is the one way a cycle could enter, and `_cascade`'s walk relies on there being none."""
        parents: Dict[str, str] = {}
        frontier = [start]
        seen = {start}
        while frontier:
            nxt = []
            for cid in frontier:
                for p in self.claims.get(cid, {}).get("premises") or []:
                    if p in seen:
                        continue
                    seen.add(p)
                    parents[p] = cid
                    if p == target:
                        path = [p]
                        while path[-1] != start:
                            path.append(parents[path[-1]])
                        return path[::-1]
                    nxt.append(p)
            frontier = nxt
        return []

    def affirm_claim(self, cid: str, note: Optional[str] = None) -> dict:
        """Clear a dependent's `premise_moved` flag (plan 0003 D2): the actor has re-read the inference against its
        premise's new grade and stands by the grade it carries. An event, no hash move, the lock stays."""
        c = self.get_claim(cid)
        flags = c.get("premise_moved")
        if not flags:
            raise Refused(f"{cid} carries no premise_moved flag; nothing to affirm")
        if note:
            c.setdefault("notes", []).append({"at": now(), "text": note})
        c.pop("premise_moved", None)
        c.setdefault("history", []).append({"at": now(), "op": "claim-affirm", "before": c["hash"], "after": c["hash"],
                                            "cleared": flags})
        self.event("claim-affirm", id=cid, hash=c["hash"], cleared=flags, premise_moved={cid: None})
        return c

    def repremise_claim(self, cid: str, old: str, new: str, unlock: bool = False) -> dict:
        """Swap one premise of an INFERENCE/SYNTHESIS claim for another active claim (a retired premise's
        successor, plan 0003 D2). The premise list is in the hash, so the claim re-hashes, loses its lock and
        re-enters the next scope; its grade is kept for the actor to confirm or change."""
        c = self.get_claim(cid)
        if ClaimKind(c["kind"]) not in PREMISE_KINDS:
            raise Refused(f"`claim repremise` applies to INFERENCE/SYNTHESIS claims; {cid} is {c['kind']}")
        premises = list(c.get("premises") or [])
        if old not in premises:
            raise Usage(f"{old} is not a premise of {cid} ({premises})")
        if new == cid:
            raise Usage("a claim cannot be its own premise")
        if new in premises:
            raise Usage(f"{new} is already a premise of {cid}")
        target = self.get_claim(new)
        path = self._premise_path(new, cid)
        if path:                                    # pyreview Phase A Correctness: a premise graph must stay acyclic
            raise Refused(f"{new} rests on {cid} (via {' -> '.join(path)}); a claim cannot premise its own dependent")
        self._guard_lock(c, unlock)
        before = c["hash"]
        c["premises"] = [new if p == old else p for p in premises]
        hashes = dict(c.get("premise_hashes") or {})
        hashes.pop(old, None)
        hashes[new] = self.premise_ref(target)
        c["premise_hashes"] = hashes
        (c.get("premise_moved") or {}).pop(old, None)
        if not c.get("premise_moved"):
            c.pop("premise_moved", None)
        self._record(c, "claim-repremise", before, "claim")
        c["history"][-1].update({"from": old, "to": new})
        return c

    def apply_recheck(self, cid: str, update: dict, reopened: bool) -> List[List[str]]:
        """Store what `recheck corpus` re-derived for one claim (relocated segments, a re-run absence or
        count). Locks are left to the recheck, which carries or releases them once every claim is done."""
        c = self.get_claim(cid)
        before = c["hash"]
        c.update(update)
        return self._record(c, "claim-recheck", before, "claim", release_locks=False, reset_dependents=reopened)

    def search_records(self, ids: Optional[List[str]]) -> List[dict]:
        """The logged searches `--searched S<n>` names (plan 0003 C3); an unknown id is Usage."""
        out = []
        for sid in ids or []:
            rec = find_search(self.flow, sid)
            if rec is None:
                raise Usage(f"no logged search {sid}; `evidence.py search` logs each search as S<n> once a registry exists")
            out.append(rec)
        return out

    def _note(self, text: str, searched: Optional[List[str]], backed: bool) -> dict:
        """One note record. A note that claims an absence (lint: 'not in corpus', 'no source', ...) is refused unless
        `searched` names a logged full-corpus search or `backed` (the item's own absence record) stands behind it; the
        note keeps the search ids (as a lead disposition does), the flow's `searches` log is the record."""
        records = self.search_records(searched)
        problem = lint.absence_note_problem(text, records, backed)
        if problem:
            raise Refused(problem)
        note: Dict[str, object] = {"at": now(), "text": text}
        if records:
            note["searched"] = [r["id"] for r in records]
        return note

    def add_note(self, cid: str, text: str, searched: Optional[List[str]] = None) -> dict:
        """Attach a note (outside the hash); one that claims an absence needs `searched` to name a logged full-corpus
        search unless the claim's own absence record backs it (plan 0003 C3)."""
        c = self.get_claim(cid)
        c.setdefault("notes", []).append(self._note(text, searched, bool(c.get("absence"))))
        self.event("claim-note", id=cid, hash=c["hash"])      # notes are outside the hash
        return c

    def log_search(self, record: dict) -> dict:
        """Log one `evidence.py search` in the flow block (plan 0003 C3) as S<n>: outside every item hash, bound into
        the chain by its event, so an absence note or a lead disposition can name the full-corpus search behind it.
        The record is `evidence_flow_state.search_record`'s shape (T-0003-c-R1), checked here as `set_ask_eval` checks."""
        problem = search_problem(record)
        if problem:
            raise Usage(problem)
        sid = next_id(self.flow, "S")
        rec = dict(record, id=sid, at=now())
        self.flow.setdefault("searches", []).append(rec)
        self.flow_event("search", id=sid, phrase=rec.get("phrase"), full_scope=rec.get("full_scope"), hits=rec.get("hits"))
        return rec

    def retire_claim(self, cid: str, reason: str, note: Optional[str] = None,
                     successors: Optional[List[str]] = None, unlock: bool = False,
                     unlock_reason: str = "actor-unlock", *, by: Optional[str] = None) -> dict:
        """Mark a claim RETIRED (immutable afterwards); the status and reason enter its hash. `unlock_reason` names
        the authority behind an unlock on a locked claim (an escalation decision, or the actor's --unlock). `by` (plan
        0006 C) names the REMEDIATE worker job, or the recorded decision, whose retire this is; absent, it is the
        actor's own judgment (`report` counts it)."""
        c = self.get_claim(cid)
        self._guard_lock(c, unlock, unlock_reason)
        before = c["hash"]
        c["status"] = STATUS_RETIRED
        c["retired"] = {"at": now(), "reason": reason, "note": note, "successors": successors or []}
        self._record(c, "claim-retire", before, "claim", by=by)
        return c

    def set_absence(self, cid: str, record: dict, unlock: bool = False, *, by: Optional[str] = None) -> dict:
        """Store a `run_absence` record on an ABSENCE claim; an earlier ABSENT/FABRICATED grade resets. `by` (plan 0006)
        names the DISPOSE worker job whose BOUNDARY path ran the record."""
        c = self.get_claim(cid)
        if ClaimKind(c["kind"]) != ClaimKind.ABSENCE:
            raise Refused(f"`claim absent` applies to ABSENCE claims; {cid} is {c['kind']}")
        self._guard_lock(c, unlock)
        before = c["hash"]
        c["absence"] = record
        if c.get("grade") in ABSENCE_GRADES:
            c["grade"] = str(Grade.PENDING)        # a re-run invalidates the old absence grade
        self._record(c, "claim-absent", before, "claim", by=by)
        return c

    def dispose_hit(self, cid: str, key: str, disposition: HitDisposition, note: Optional[str],
                    unlock: bool = False, *, by: Optional[str] = None) -> dict:
        """Dispose one absence hit by key; the record's result is re-derived (SUPPORTS kills the absence). `by` (plan
        0006) names the DISPOSE worker job whose BOUNDARY path disposed it."""
        c = self.get_claim(cid)
        absence = c.get("absence")
        if not absence:
            raise Refused(f"{cid} has no absence record")
        if not any(h["key"] == key for h in absence.get("hits", [])):
            raise Usage(f"{cid} has no hit {key}; keys are listed by `claim show {cid}`")
        if disposition == HitDisposition.OTHER and not note:
            raise Usage("disposition OTHER requires --note")
        self._guard_lock(c, unlock)
        before = c["hash"]
        absence.setdefault("dispositions", {})[key] = {"disposition": str(disposition), "note": note, "at": now()}
        absence["result"] = str(absence_result(absence))
        if c.get("grade") in ABSENCE_GRADES and absence["result"] not in (AbsenceResult.ABSENT,
                                                                           AbsenceResult.HITS_DISPOSED):
            c["grade"] = str(Grade.PENDING)
        self._record(c, "claim-dispose-hit", before, "claim", by=by)
        return c

    def set_count(self, cid: str, record: dict, unlock: bool = False) -> dict:
        c = self.get_claim(cid)
        if ClaimKind(c["kind"]) != ClaimKind.COUNT:
            raise Refused(f"`claim count` applies to COUNT claims; {cid} is {c['kind']}")
        self._guard_lock(c, unlock)
        before = c["hash"]
        c["count"] = record
        self._record(c, "claim-count", before, "claim")
        return c

    # ----- findings

    def _finding_round(self) -> Tuple[Optional[int], Optional[str]]:
        """(round, phase) a new finding belongs to (plan 0004 A3): the open round, else the latest round (findings are
        added after their round closes, since a FINDING build needs quiet); (None, None) before any round."""
        rounds = self.flow.get("rounds") or {}
        n = self.flow.get("open_round")
        if n is None and rounds:
            n = max(int(k) for k in rounds)
        rnd = rounds.get(str(n)) if n is not None else None
        return (n, rnd.get("phase")) if rnd else (None, None)

    def add_finding(self, text: str, kind: FindingKind, supports: List[str], against: List[str],
                    load_bearing: bool, cap: Optional[str], successor_of: Optional[str] = None,
                    by: Optional[str] = None) -> dict:
        """A finding over active claims; its tier is never stored, always computed (`finding_tier`). It records the
        round and phase it was made in (plan 0004 A3: its phase for `phases_of`), and `successor_of` the finding it
        continues (a retired or FAILed one). A FAILed predecessor settles only once it is RETIRED and this one is locked
        (`finding retire F --successor` or `finding edit` retires it). The text and supports of a retired finding that
        carried a FAIL are refused without `successor_of` (pyreview A Security-Ops: a re-add would restart its lineage)."""
        if not text.strip():
            raise Usage("a finding needs --text")
        for cid in supports + against:
            self.get_claim(cid)
        if set(supports) & set(against):
            raise Usage("a claim cannot both support and oppose one finding")
        if successor_of:
            pred = self.get_finding(successor_of)
            failed = (self.flow.get("remediation") or {}).get("failed", {})
            if pred.get("status") != STATUS_RETIRED and successor_of not in failed:
                raise Usage(f"{successor_of} is active and not FAILED; --successor-of continues a retired or FAILED "
                            "finding (`finding retire` it, or `finding edit` does both)")
        else:
            twin = self._failed_twin(text, supports, against)
            if twin:
                raise Refused(f"{twin} carried this text over these supports, was FAILed and retired; re-adding it as a new "
                              f"finding would restart its lineage. Pass --successor-of {twin} (the FAIL count follows), "
                              "or change the text")
        fid = self.next_id("F")
        round_no, phase = self._finding_round()
        f = {"id": fid, "kind": str(kind), "text": text, "supports": list(dict.fromkeys(supports)),
             "against": list(dict.fromkeys(against)), "load_bearing": bool(load_bearing), "cap": cap,
             "notes": [], "status": STATUS_ACTIVE, "lock": None, "history": [], "created_at": now(),
             "round": round_no, "phase": phase, "retired": None,
             "lineage": {"predecessors": [successor_of] if successor_of else []}}
        self.findings[fid] = f
        self._record(f, "finding-add", None, "finding", by=by)      # plan 0006 K: `by="worker J<n>"` for the FINDINGS worker
        return f

    def _failed_twin(self, text: str, supports: List[str], against: List[str]) -> Optional[str]:
        """A RETIRED finding with this text (normalized), supports and againsts that a witness FAILed, or None."""
        key = (" ".join(text.lower().split()), sorted(set(supports)), sorted(set(against)))
        verdicts = self.flow.get("verdicts") or {}
        for fid, f in self.findings.items():
            if f.get("status") != STATUS_RETIRED or key != (" ".join(str(f.get("text") or "").lower().split()),
                                                            sorted(set(f.get("supports") or [])),
                                                            sorted(set(f.get("against") or []))):
                continue
            if any((v.get("outcomes") or {}).get(fid, {}).get("outcome") == "FAILED" for v in verdicts.values()):
                return fid
        return None

    def _finding_ancestors(self, fid: str) -> set:
        """Every finding above fid in its lineage (successor-of links and retired.successors links)."""
        preds: Dict[str, set] = {}
        for iid, f in self.findings.items():
            preds.setdefault(iid, set()).update((f.get("lineage") or {}).get("predecessors") or [])
            for s_id in (f.get("retired") or {}).get("successors") or []:
                preds.setdefault(s_id, set()).add(iid)
        out: set = set()
        frontier = set(preds.get(fid, ()))
        while frontier:
            out |= frontier
            frontier = {p for x in frontier for p in preds.get(x, ()) if p not in out}
        return out

    def get_active_finding(self, fid: str) -> dict:
        """The finding, refused when RETIRED (retired items are immutable; a successor carries the lineage)."""
        f = self.get_finding(fid)
        if f.get("status") == STATUS_RETIRED:
            raise Refused(f"finding {fid} is RETIRED; retired items are immutable")
        return f

    def retire_finding(self, fid: str, reason: str, *, note: Optional[str] = None, successor: Optional[str] = None,
                       unlock: bool = False, unlock_reason: str = "actor-unlock") -> dict:
        """Mark a finding RETIRED (plan 0004 A3, d-7: a FAILed finding had no correction path): the status, reason and
        successors enter its hash, it leaves the point of use and every scope, and a FAIL-set entry on it settles once
        every successor is locked (`evidence_flow.settle_retired`). The link lives on the retired finding only, so
        naming an already locked successor leaves that successor's hash and lock untouched."""
        f = self.get_active_finding(fid)
        if not reason.strip():
            raise Usage("--reason must say why the finding is retired")
        if successor is not None:
            succ = self.get_active_finding(successor)
            if succ["id"] == fid or succ["id"] in self._finding_ancestors(fid):
                raise Usage(f"{successor} cannot succeed {fid}: it is the finding itself or its own ancestor")
        self._guard_lock(f, unlock, unlock_reason)
        before = f["hash"]
        f["status"] = STATUS_RETIRED
        f["retired"] = {"at": now(), "reason": reason, "note": note, "successors": [successor] if successor else []}
        self._record(f, "finding-retire", before, "finding")
        return f

    def link_finding(self, fid: str, supports: List[str], against: List[str], unlock: bool = False) -> dict:
        """Add supports/againsts to a finding (a claim may not be both)."""
        f = self.get_active_finding(fid)
        for cid in supports + against:
            self.get_claim(cid)
        if set(f["supports"] + supports) & set(f["against"] + against):
            raise Usage("a claim cannot both support and oppose one finding")
        self._guard_lock(f, unlock)
        before = f["hash"]
        f["supports"] = list(dict.fromkeys(f["supports"] + supports))
        f["against"] = list(dict.fromkeys(f["against"] + against))
        self._record(f, "finding-link", before, "finding")
        return f

    def finding_tiers(self) -> Dict[str, str]:
        """Every finding's computed tier, by id (used to detect a tier moved by a re-grouping)."""
        return {fid: str(self.finding_tier(f)[0]) for fid, f in self.findings.items()}

    def finding_tier(self, f: dict) -> Tuple[FindingTier, dict]:
        """Computed, never typed. T1 = at least 2 independence groups among SUPPORTED, active
        supports; T2 = 1; T2-CEILING = 1 (or 0) plus an ABSENT absence claim among the supports;
        INFERENCE for inference findings; UNSUPPORTED otherwise."""
        groups = set()
        absence_leg = False
        supported, pending, retired = [], [], []
        for cid in f.get("supports", []):
            c = self.claims.get(cid)
            if c is None:
                continue
            if c.get("status") != STATUS_ACTIVE:
                retired.append(cid)
                continue
            if c["kind"] == ClaimKind.ABSENCE and c.get("grade") == Grade.ABSENT:
                absence_leg = True
                continue
            if c.get("grade") == Grade.SUPPORTED:
                supported.append(cid)
                sids = [s["sid"] for s in c.get("segments", [])] or [c.get("attributed_sid")]
                for sid in sids:
                    if sid:
                        groups.add(self.group_of(sid))
            elif c.get("grade") == Grade.PENDING:
                pending.append(cid)
        detail = {"groups": sorted(g for g in groups if g), "supported": supported, "pending": pending,
                  "retired_supports": retired, "absence_leg": absence_leg,
                  "against": [a for a in f.get("against", []) if self.claims.get(a, {}).get("status") == STATUS_ACTIVE]}
        if f.get("kind") == FindingKind.INFERENCE:
            return FindingTier.INFERENCE, detail
        n = len(detail["groups"])
        if n >= 2:
            return FindingTier.T1, detail
        if absence_leg:
            return FindingTier.T2_CEILING, detail
        if n == 1:
            return FindingTier.T2, detail
        return FindingTier.UNSUPPORTED, detail

    # ----- leads

    def add_lead(self, text: str, round_no: Optional[int], successor_of: Optional[str] = None, *,
                 by: Optional[str] = None) -> dict:
        """A new OPEN lead; `successor_of` names the retired (or FAILED) lead it continues (plan 0003 A12: a lead
        whose text a witness FAILed is remediated by a successor, as a claim is). `by` names the worker job that
        found the gap (plan 0006; an ASK worker's `thin_spots.new`)."""
        if not str(text or "").strip():
            raise Usage("a lead needs --text")
        if successor_of:
            pred = self.get_lead(successor_of)
            failed = (self.flow.get("remediation") or {}).get("failed", {})
            if pred.get("status") != STATUS_RETIRED and successor_of not in failed:
                raise Usage(f"{successor_of} is active and not FAILED; --successor-of continues a retired or FAILED lead")
        lid = self.next_id("L")
        ld = {"id": lid, "text": text, "round": round_no, "disposition": {"kind": str(LeadDisposition.OPEN)},
              "notes": [], "status": STATUS_ACTIVE, "lock": None, "history": [], "created_at": now(), "retired": None,
              "lineage": {"predecessors": [successor_of] if successor_of else []}}
        self.leads[lid] = ld
        self._record(ld, "lead-add", None, "lead", by=by)
        return ld

    def get_active_lead(self, lid: str) -> dict:
        """The lead, refused when RETIRED (retired items are immutable; a successor carries the lineage)."""
        ld = self.get_lead(lid)
        if ld.get("status") == STATUS_RETIRED:
            raise Refused(f"lead {lid} is RETIRED; retired items are immutable")
        return ld

    def dispose_lead(self, lid: str, disposition: dict, *, unlock: bool = False,
                     searched: Optional[List[str]] = None, by: Optional[str] = None) -> dict:
        """Replace a lead's disposition (validated by the CLI against the per-disposition fields). A reason that claims
        an absence needs `searched` to name a logged full-corpus search (plan 0003 C3), unless the disposition's
        BOUNDARY claim carries an absence record; the search ids enter the disposition and so the hash. `by` (plan
        0006) names the DISPOSE worker job whose entry this is; the lock and outstanding guards are the actor's
        (a worker never unlocks, and its own manifest is INGESTED before the apply, tracker 0018 a-11)."""
        ld = self.get_active_lead(lid)
        records = self.search_records(searched)
        backed = bool((self.claims.get(str(disposition.get("claim") or "")) or {}).get("absence"))
        problem = lint.absence_note_problem(disposition.get("reason"), records, backed)
        if problem:
            raise Refused(problem)
        if records:
            disposition = dict(disposition, searched=[r["id"] for r in records])
        if disposition.get("kind") == LeadDisposition.CHASED:
            self._check_chase(disposition)
            overlap = lint.disposition_overlap(self, ld, disposition)
            if overlap:                      # plan 0005 B5: a note on the disposition (hashed, on the card), never a refusal
                disposition = dict(disposition, lint=overlap)
        released_by = (self._release_fail(lid) if disposition.get("kind") != LeadDisposition.CHASED
                       and self._chase_unlocked(lid) else None)
        if disposition.get("kind") != LeadDisposition.CHASED and self._chase_released(lid):
            if not unlock:
                raise Refused(f"{lid} was released by `deferred-chased`; a change away from CHASED before a witness "
                              "judges it again (a PASS or a FAIL) needs --unlock")
            self._guard_outstanding(ld, "actor-unlock")
            self.set_lock(ld, None, "actor-unlock")      # the actor's decision is on the record, not the chase's
        if self._is_deferred_chase(ld, disposition, unlock):
            # Plan 0004 B5 (G2 R8 row 8): chasing a DEFERRED lead is the progress round close demands, not a content
            # dispute, so it needs no --unlock; the unlock is recorded as `deferred-chased` and the CHASED content goes
            # before a witness again. The frozen rule still holds: never under a running witness.
            self._guard_outstanding(ld, "actor-unlock")
            self.set_lock(ld, None, "deferred-chased")
        elif self._is_deferred_redefer(ld, disposition, unlock):
            # Plan 0006 J (A-7; G5 E-8, G6 D8): a locked DEFERRED lead carried into the open round and not reached by its
            # asks is deferred again to a later round: the same judgment moved, not disputed. Every text said "defer it
            # again" while only CHASED released the lock, so the DISPOSE rebuild refused the same rows and `--closing`
            # printed another DISPOSE. The unlock is recorded as `deferred-redeferred`; the new DEFERRED goes before the
            # round's witness again.
            self._guard_outstanding(ld, "actor-unlock")
            self.set_lock(ld, None, "deferred-redeferred")
        else:
            self._guard_lock(ld, unlock)
        before = ld["hash"]
        ld["disposition"] = disposition
        self._record(ld, "lead-dispose", before, "lead", by=by)
        if released_by:      # plan 0006 H2: the FAIL that ended the `deferred-chased` release, beside its unlock trace
            ld["history"][-1]["released_by"] = released_by
        return ld

    def dispose_lock_problem(self, ld: dict, disposition: dict) -> Optional[str]:
        """Why `dispose_lead` would need `--unlock` for this disposition (plan 0006 B3: a worker never unlocks, so the
        DISPOSE apply asks here and rejects the entry before any write): the lead is locked and this is not the
        `deferred-chased` path, or it was released by `deferred-chased` and the disposition moves away from CHASED."""
        kind = (ld.get("disposition") or {}).get("kind")
        if is_locked(ld) and not (self._is_deferred_chase(ld, disposition, False)
                                  or self._is_deferred_redefer(ld, disposition, False)):
            return (f"{ld['id']} is locked (a witness PASSed it as {kind}); only CHASED by an ask or claims of the open "
                    "round (deferred-chased), or DEFERRED to a later round when the open round carries it "
                    "(deferred-redeferred), releases it, and a worker never unlocks")
        if disposition.get("kind") != LeadDisposition.CHASED and self._chase_released(ld["id"]):
            return (f"{ld['id']} was released by `deferred-chased`; a change away from CHASED before a witness judges it "
                    "again (a PASS or a FAIL) needs the actor's --unlock")
        return None

    def _check_chase(self, disposition: dict) -> None:
        """A CHASED disposition names what chased the lead in its round (plan 0005 B1; G3 tracker 0014 rows 11-12: only
        `--ask` existed, its existence was never checked, and a claims-only chase round could not record CHASED): exactly
        one of `ask` (an ask of that round) or `claims` (active claims registered in that round)."""
        n = disposition.get("round")
        aid, cids = disposition.get("ask"), disposition.get("claims")
        if bool(aid) == bool(cids):
            raise Usage("disposition CHASED names exactly one of --ask A<n> (the ask that chased it) or --claims "
                        "C<a>,C<b> (the corpus claims a chase round registered for it)")
        if aid:
            a = self.asks.get(str(aid))
            if a is None:
                raise Refused(f"CHASED --ask {aid}: no such ask")
            if a.get("status") != STATUS_ACTIVE:              # pyreview B Correctness: the same bar as the claims form
                raise Refused(f"CHASED --ask {aid} is {a.get('status')}, not an active ask")
            if a.get("round") != n:
                raise Refused(f"CHASED --ask {aid} belongs to round {a.get('round')}, not --to-round {n}")
            return
        for cid in cids:
            c = self.claims.get(str(cid))
            if c is None or c.get("status") != STATUS_ACTIVE:
                raise Refused(f"CHASED --claims {cid}: not an active claim")
            if c.get("round") != n:
                raise Refused(f"CHASED --claims {cid} was registered in round {c.get('round')}, not --to-round {n}")

    def _is_deferred_chase(self, ld: dict, disposition: dict, unlock: bool) -> bool:
        """A locked DEFERRED lead chased in the open round by an ask of that round, or by active claims registered in
        it (plan 0005 B1: the claims form makes the documented `deferred-chased` path reachable from a chase round)
        (pyreview Phase B, Security-Ops THREAT-4: free CHASED fields let a witnessed lead be released for any round
        and ask, then moved anywhere)."""
        if unlock or not is_locked(ld) or (ld.get("disposition") or {}).get("kind") != LeadDisposition.DEFERRED:
            return False
        if disposition.get("kind") != LeadDisposition.CHASED:
            return False
        n = self.flow.get("open_round")
        if n is None or disposition.get("round") != n:
            return False
        if disposition.get("ask"):
            ask = self.asks.get(str(disposition.get("ask") or ""))
            return bool(ask) and ask.get("status") == STATUS_ACTIVE and ask.get("round") == n
        cids = disposition.get("claims") or []
        return bool(cids) and all((self.claims.get(str(c)) or {}).get("round") == n for c in cids)

    def _is_deferred_redefer(self, ld: dict, disposition: dict, unlock: bool) -> bool:
        """A locked DEFERRED lead the open round carries, deferred again to a round after the open one (plan 0006 J,
        A-7): the one other disposition besides CHASED that releases the lock without `--unlock`."""
        if unlock or not is_locked(ld) or (ld.get("disposition") or {}).get("kind") != LeadDisposition.DEFERRED:
            return False
        if disposition.get("kind") != LeadDisposition.DEFERRED:
            return False
        n = self.flow.get("open_round")
        if n is None or ld["id"] not in (self.flow["rounds"].get(str(n)) or {}).get("carry", []):
            return False
        to = disposition.get("round")
        return isinstance(to, int) and to > int(n)

    def _release_fail(self, lid: str) -> Optional[str]:
        """The verdict id of a witness FAIL on the lead at its current hash, else None. On a `deferred-chased` lead that
        FAIL can only judge the released CHASED content: the CHASED write moved the hash, and a PASS pops the entry."""
        f = (self.flow.get("remediation") or {}).get("failed", {}).get(lid)
        return f.get("verdict") if f and f.get("hash") == self.leads[lid]["hash"] else None

    def _chase_unlocked(self, lid: str) -> bool:
        """The lead's last lock event is a `deferred-chased` unlock (no witness has locked it since)."""
        for ev in reversed(self.data["events"]):
            d = ev.get("detail") or {}
            if ev.get("op") in LOCK_EVENTS and d.get("id") == lid:
                return ev["op"] == "unlock" and d.get("reason") == "deferred-chased"
        return False

    def _chase_released(self, lid: str) -> bool:
        """The lead was released by `deferred-chased` and no witness has FAILed the released content since (plan 0006
        H2, G5 G-3: "before a witness judges it again" is met by a FAIL too; counting only a PASS left a FAILed L29
        re-disposable by the actor's --unlock alone)."""
        return self._chase_unlocked(lid) and not self._release_fail(lid)

    def retire_lead(self, lid: str, reason: str, *, note: Optional[str] = None, successor: Optional[str] = None,
                    unlock: bool = False, unlock_reason: str = "actor-unlock", by: Optional[str] = None) -> dict:
        """Mark a lead RETIRED for a successor lead (plan 0003 A12, T-0002-g-17): the status and reason enter its
        hash (v3), the successor records this lead as its predecessor (so a remediation scopes it), and the
        retired lead leaves the FAIL set when its successors are judged, like a claim. `by` (plan 0006 C) names the
        REMEDIATE worker job, or the recorded decision, whose retire this is."""
        ld = self.get_active_lead(lid)
        if not reason.strip():
            raise Usage("--reason must say why the lead is retired")
        succ = self.get_active_lead(successor) if successor else None
        if succ is not None and succ["id"] == lid:
            raise Usage("a lead cannot succeed itself")
        self._guard_lock(ld, unlock, unlock_reason)
        before = ld["hash"]
        ld["status"] = STATUS_RETIRED
        ld["retired"] = {"at": now(), "reason": reason, "note": note, "successors": [successor] if successor else []}
        self._record(ld, "lead-retire", before, "lead", by=by)
        if succ is not None and lid not in (succ.get("lineage") or {}).get("predecessors", []):
            self._guard_lock(succ, unlock)
            s_before = succ["hash"]
            succ.setdefault("lineage", {"predecessors": []}).setdefault("predecessors", []).append(lid)
            self._record(succ, "lead-lineage", s_before, "lead", by=by)
        return ld

    # ----- asks (Phase C: one NotebookLM answer, split into sentences by the tool, never by the actor)

    def get_ask(self, aid: str) -> dict:
        a = self.asks.get(aid)
        if a is None:
            raise Usage(f"no ask {aid}")
        return a

    def add_ask(self, round_no: int, phase: Optional[str], question: Optional[str], answer: str,
                sentences: List[str], source: dict, references: Optional[List[dict]] = None,
                grounding: Optional[dict] = None, probe: Optional[str] = None) -> dict:
        """Register an answer under the open round; its sentences are numbered from 1. `references` is NotebookLM's
        own citation list (plan 0003 C1: what `claim draft` works from) and `grounding` the health line computed at
        ask time; both are provenance outside the hash, which the answer file's sha already covers. `probe` (plan 0005
        B8, `ask --probe falsification`) tags the ask as a disconfirmation probe; it enters the hash and the card."""
        if not sentences:
            raise Refused("the answer holds no sentence; an empty answer is not an ask record")
        if probe is not None and probe not in PROBE_KINDS:
            raise Usage(f"--probe takes one of {list(PROBE_KINDS)}, not {probe!r}")
        aid = self.next_id("A")
        a = {"id": aid, "round": round_no, "phase": phase, "question": question, "answer": answer,
             "answer_sha": source.get("answer_sha"), "sentences": sentences, "eval": None, "source": source,
             "references": references, "grounding": grounding,
             "notes": [], "status": STATUS_ACTIVE, "lock": None, "history": [], "created_at": now()}
        if probe:
            a["probe"] = probe
        self.asks[aid] = a
        self._record(a, "ask-add", None, "ask")
        return a

    def set_ask_eval(self, aid: str, record: dict, unlock: bool = False, *, by: Optional[str] = None,
                     misreadings: Optional[List[dict]] = None, except_build: Optional[str] = None) -> dict:
        """Record an ask's bidirectional eval (plan 0003 B1; the five checks of methodology SKILL.md phase 3): the
        fields enter the ask hash, so a changed eval puts the ask before a witness again. `thin_spots` names leads
        that exist (or is empty for `none`); the quality of the eval stays the actor's, only its shape is checked.
        Plan 0006: `by` names the worker job whose output this is (the card prints `recorded by worker J3`; it is
        provenance outside the hash) and `misreadings` the answer sentences the worker found misread, each with its
        locating segments (inside the hash, `eval_payload`). A worker's apply runs while sibling shards of its own
        build still hold the ask (the CLAIMS-only shards of a long draft), so it passes `except_build`, its build id:
        those shards are exempt from the outstanding guard and every other manifest still freezes the ask; the lock
        guard is unchanged (a worker never unlocks)."""
        a = self.get_ask(aid)
        if a.get("status") != STATUS_ACTIVE:
            raise Refused(f"ask {aid} is {a.get('status')}; retired items are immutable")
        problem = self._eval_problem(record)
        if problem:
            raise Usage(problem)
        self._guard_lock(a, unlock, by or "actor-unlock", except_build)
        before = a["hash"]
        a["eval"] = {k: record.get(k) for k in EVAL_FIELDS}
        a["eval"]["thin_spots"] = sorted(dict.fromkeys(record.get("thin_spots") or []), key=id_order)
        a["eval"]["at"] = now()
        if by:
            a["eval"]["by"] = by
        if misreadings:
            a["eval"]["misreadings"] = list(misreadings)
        self._record(a, "ask-eval", before, "ask", by=by)
        return a

    def eval_problem(self, record: dict) -> Optional[str]:
        """Why an eval record would be refused (`_eval_problem`), for a caller that validates before it writes anything
        (plan 0006: the ASK worker's EVAL section is checked whole before a lead is added)."""
        return self._eval_problem(record)

    def _eval_problem(self, record: dict) -> Optional[str]:
        """Why an eval record is refused: a check left blank, or a thin spot that is not an active lead. No field has a
        length cap (plan 0006 J, G6 I-2): the witness card shows every field whole, so the hash and the card agree."""
        missing = [k for k in EVAL_TEXT_FIELDS if not str(record.get(k) or "").strip()]
        if missing:
            return f"an eval needs every one of the five checks; missing {missing}"
        bad = [lid for lid in record.get("thin_spots") or []
               if lid not in self.leads or self.leads[lid].get("status") != STATUS_ACTIVE]
        if bad:
            return f"--thin-spots names {bad}, which are not active leads; add the lead first or pass `none`"
        return None

    def covered_sentences(self, aid: str) -> set:
        """The sentence numbers of ask aid that active claims cite as their origin."""
        out: set = set()
        for c in self.claims.values():
            origin = c.get("origin") or {}
            if c.get("status") == STATUS_ACTIVE and origin.get("ask") == aid:
                out.update(origin.get("sentences") or [])
        return out


@contextmanager
def open_registry(root: Path, write: bool = True, paused_ok: bool = False,
                  after_save: Optional[Callable[[Registry], None]] = None,
                  ignore: Tuple[str, ...] = ()) -> Iterator[Registry]:
    """write=True: take the registry lock, load, yield, save (nothing is written when the block raises, or when it
    called `reg.discard()`: then `after_save` does not run either), then
    run `after_save(reg)` still under the lock (the gate projection and the head anchor); refused while an
    escalation is open (the phase is paused) unless `paused_ok` (the user-only resolve) or its kind is in `ignore`.
    write=False: load without the lock and never save."""
    if write:
        with locked(root / LOCK_NAME):
            reg = Registry.load(root)
            if not paused_ok:
                reg.require_no_escalation(ignore)
            yield reg
            if reg.discarded:
                return
            reg.save()
            if after_save is not None:
                after_save(reg)
    else:
        yield Registry.load(root)


