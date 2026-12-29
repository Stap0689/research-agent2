#!/usr/bin/env python3
"""evidence_recheck.py -- `recheck corpus` (plan 0002 Phase C): the only way past a corpus refresh.

After `dump --refresh` the registry's pin no longer matches the corpus and every mutation refuses.
The recheck re-derives every active claim against the new corpus and then re-pins:

  * every segment is re-located with its own find phrase and occurrence; the quote must come back
    norm-equal (offsets, tier and variant may move);
  * every absence record is re-run with its phrase, actor needles and name words; its hits must
    come back as the same set (identified by source, needle, needle kind, norm(text) and ordinal,
    never by offset), name-word presence must not change, and the dispositions follow their hits
    to the new keys;
  * every COUNT record is re-counted and must come back with the same per-source totals.

A claim that comes back the same is CLEAN: a lock it held moves to its new hash (a lock event,
"carried by corpus-recheck"), because a deterministic re-derivation found the judged content intact.
A vanished or changed quote, a new or vanished hit, or a changed count makes the claim REOPENED:
its grade goes back to PENDING, its lock is released, and so is every lock that rests on it
(INFERENCE/SYNTHESIS dependents, the findings citing it, a BOUNDARY lead naming it). The recheck
voids every outstanding manifest: a witness judging the old corpus must not lock the new one, and its
verdict is refused at ingest by name. The image-token rotation NotebookLM applies on every
fetch changes `content_sha` but not `stable_content_sha` and never the norm of a located quote, so a
refresh with no textual change rechecks clean.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

from collections import Counter
from typing import Dict, List, Optional, Set, Tuple

import evidence_flow_state as fs
import evidence_text as et
import witness_state as ws
from evidence_corpus import Corpus, SpanError
from evidence_io import Refused, Usage, now
from evidence_prepare import locate_segment, run_absence, run_count
from evidence_schema import (ABSENCE_GRADES, LOCKABLE_KINDS, STATUS_ACTIVE, AbsenceResult, CountMode, Grade,
                             absence_result, is_locked)
from evidence_store import Registry

CLEAN, REOPENED, UNTOUCHED = "CLEAN", "REOPENED", "UNTOUCHED"


def _hit_ids(hits: List[dict]) -> Dict[Tuple, str]:
    """{(sid, needle, needle_kind, norm text, ordinal): key}: a hit's identity without its offsets."""
    out: Dict[Tuple, str] = {}
    seen: Counter = Counter()
    for h in sorted(hits, key=lambda x: (x["sid"], x["start"], x["end"], x["needle"])):
        base = (h["sid"], h["needle"], h.get("needle_kind"), et.norm(h.get("text") or ""))
        seen[base] += 1
        out[base + (seen[base],)] = h["key"]
    return out


def _segments(corpus: Corpus, c: dict) -> Tuple[List[dict], List[str]]:
    new, problems = [], []
    for i, s in enumerate(c.get("segments", []), 1):
        occurrence = s.get("occurrence") if int(s.get("of") or 1) > 1 else None
        try:
            seg = locate_segment(corpus, corpus.resolve_sid(s["sid"]), s["find"], occurrence,
                                 s.get("tier") == et.Tier.FUZZY)
        except (SpanError, Usage, Refused) as exc:
            problems.append(f"segment {i} ({s['sid'][:8]}) no longer locates: {exc}")
            continue
        if et.norm(seg["quote"]) != et.norm(s["quote"]):
            problems.append(f"segment {i} ({s['sid'][:8]}) now extracts a different quote")
            continue
        new.append(seg)
    return (c.get("segments", []) if problems else new), problems


def _absence(reg: Registry, corpus: Corpus, record: dict) -> Tuple[dict, List[str]]:
    actor = record.get("actor_needles")
    if actor is None:     # a record written before actor_needles was stored: the FULL actor needles
        actor = [n["text"] for n in record.get("needles", []) if n.get("source") == "actor" and n.get("kind") == "FULL"]
    new = run_absence(reg, corpus, record["phrase"], actor, record.get("name_words") or [],
                      int(record.get("window") or et.DEFAULT_WINDOW), pinned=False)
    old_ids, new_ids = _hit_ids(record.get("hits", [])), _hit_ids(new["hits"])
    old_disp = record.get("dispositions", {})
    new["dispositions"] = {new_ids[i]: old_disp[k] for i, k in old_ids.items() if i in new_ids and k in old_disp}
    new["result"] = str(absence_result(new))
    problems = []
    added, gone = set(new_ids) - set(old_ids), set(old_ids) - set(new_ids)
    if added:
        problems.append(f"absence re-run has {len(added)} new hit(s)")
    if gone:
        problems.append(f"absence re-run lost {len(gone)} hit(s)")
    if new["name_words_present"] != record.get("name_words_present"):
        problems.append("name-word presence changed")
    return new, problems


def _count(reg: Registry, corpus: Corpus, record: dict) -> Tuple[dict, List[str]]:
    scope = record.get("scope")
    sid = corpus.resolve_sid(scope) if scope and scope != "evidence" else None
    new = run_count(reg, corpus, record["needle"], CountMode(record["mode"]), sid, pinned=False)
    same = all(new[k] == record.get(k) for k in ("per_sid", "total", "whole_word_total"))
    return new, ([] if same else [f"count changed: total {record.get('total')} -> {new['total']}"])


def recheck_claim(reg: Registry, corpus: Corpus, c: dict) -> Tuple[str, List[str], dict]:
    """(CLEAN | REOPENED | UNTOUCHED, problems, the fields to store) for one active claim."""
    update: dict = {}
    problems: List[str] = []
    if c.get("segments"):
        segs, p = _segments(corpus, c)
        problems += p
        update["segments"] = segs
    if c.get("absence"):
        record, p = _absence(reg, corpus, c["absence"])
        problems += p
        update["absence"] = record
        if c.get("grade") in ABSENCE_GRADES and record["result"] not in (AbsenceResult.ABSENT,
                                                                          AbsenceResult.HITS_DISPOSED):
            update["grade"] = str(Grade.PENDING)
    if c.get("count"):
        record, p = _count(reg, corpus, c["count"])
        problems += p
        update["count"] = record
    if not update:
        return UNTOUCHED, [], {}
    if problems:
        update["grade"] = str(Grade.PENDING)     # the judged content is gone; nothing it earned stands
    return (REOPENED if problems else CLEAN), problems, update


def _tainted(reg: Registry, reopened: Set[str]) -> Set[str]:
    """The reopened claims plus everything resting on them: premise descendants, findings citing any
    of those, BOUNDARY leads naming any of those."""
    claims = set(reopened)
    frontier = set(reopened)
    while frontier:
        nxt = {cid for cid, c in reg.claims.items() if cid not in claims and set(c.get("premises") or []) & frontier}
        claims |= nxt
        frontier = nxt
    findings = {fid for fid, f in reg.findings.items()
                if (set(f.get("supports", [])) | set(f.get("against", []))) & claims}
    leads = {lid for lid, ld in reg.leads.items() if (ld.get("disposition") or {}).get("claim") in claims}
    return claims | findings | leads


def _check_roles(reg: Registry, corpus: Corpus) -> None:
    """A refresh keeps every surviving source's role and group (dump carries them over); a change here
    was made by hand and would launder a role edit through the recheck."""
    pin = reg.corpus_pin
    changed = sorted(sid for sid in corpus.by_sid if sid in pin.get("roles", {})
                     and (corpus.role(sid) != pin["roles"][sid]
                          or corpus.group(sid) != pin.get("groups", {}).get(sid, sid)))
    if changed:
        raise Refused(f"{len(changed)} source(s) changed role or group outside `source set-role|set-group` "
                      f"({[s[:8] for s in changed[:5]]}); restore them before the recheck")


def recheck_manifest(reg: Registry, corpus: Corpus, rec: dict) -> dict:
    """The witness's Step 0 (`recheck --manifest`): replay every locate, absence and count of the scoped
    claims against the pinned corpus and recompute every scoped item's hash. CLEAN when every scoped item
    still carries the hash the manifest bound and every re-derivation comes back the same; CHANGED names what
    moved (an actor edit since the build, or a manifest no longer OUTSTANDING). Read-only; DRIFT when the
    corpus on disk is not the pinned one (the registry refuses everything until `recheck corpus`)."""
    m = rec["manifest"]
    drift = reg.corpus_drift(corpus)
    changed: Dict[str, str] = {}
    if drift:
        return {"manifest": m["sha"][:12], "result": "DRIFT", "items": 0, "changed": {"corpus": drift},
                "registry": reg.data.get("head")}
    if rec["status"] != fs.OUTSTANDING:
        changed["manifest"] = f"status {rec['status']}, not OUTSTANDING"
    if m["corpus"].get("manifest_sha256") != reg.corpus_pin.get("manifest_sha256"):
        changed["corpus"] = "the manifest names an earlier corpus pin"
    n = 0
    exempt: Dict[str, str] = {}
    for kind, iid, scoped in fs.scope_items(m):
        n += 1
        item = reg.item_map(kind).get(iid)
        if item is None:
            changed[iid] = "item missing"
            continue
        if item["hash"] != scoped:
            jid = sibling_job_moved(reg, m, iid, item)
            if jid:
                # Plan 0006 B1 (tracker 0018 deviation): the EVAL shard's apply moves the ask's hash under its own
                # build's CLAIMS-only shards by design; the claims apply reads the frozen stage, never that hash.
                exempt[iid] = (f"hash moved {scoped[:12]} -> {item['hash'][:12]} by this build's own job {jid} (the EVAL "
                               f"section of a sibling shard); no change for a {m['role']} worker")
                continue
            changed[iid] = f"hash moved {scoped[:12]} -> {item['hash'][:12]}"
            continue
        if kind == "claim" and item.get("status") == STATUS_ACTIVE:
            status, problems, update = recheck_claim(reg, corpus, item)
            if status == REOPENED:
                changed[iid] = "; ".join(problems)
            elif update and reg.claim_hash(dict(item, **update)) != item["hash"]:
                changed[iid] = "re-derivation gives a different hash"
    return {"manifest": m["sha"][:12], "result": "CHANGED" if changed else "CLEAN", "items": n, "changed": changed,
            "exempt": exempt, "registry": reg.data.get("head")}


def sibling_job_moved(reg: Registry, m: dict, iid: str, item: dict) -> Optional[str]:
    """The ingested job of another shard of the same WORKER build whose applied EVAL section left `iid` (an ask) at
    its current hash, or None. The one hash move a worker's Step 0 accepts (plan 0006 B1): any other move, and any
    move on a witness manifest, still reads CHANGED."""
    if m.get("role") not in fs.WORKER_ROLES:
        return None
    for jid, j in fs.jobs_in_order(reg.flow):
        if j.get("manifest") == m["sha"]:
            continue
        jm = (reg.flow["manifests"].get(str(j.get("manifest"))) or {}).get("manifest") or {}
        if jm.get("build") != m.get("build"):
            continue
        ev = (j.get("applied") or {}).get(fs.SECTION_EVAL) or {}
        if ev.get("ask") == iid and ev.get("hash") == item["hash"][:12]:
            return jid
    return None


def recheck_corpus(reg: Registry, corpus: Corpus) -> Optional[dict]:
    """Re-derive every active claim against the new corpus, carry or release locks, re-pin. Returns
    None when the corpus is the pinned one (nothing to do)."""
    pin = reg.corpus_pin
    if corpus.manifest_sha256 == pin.get("manifest_sha256"):
        return None
    m = corpus.manifest
    if m.get("content_sha") == pin.get("content_sha") and m.get("stable_content_sha") == pin.get("stable_content_sha"):
        raise Refused("corpus content is unchanged and only the manifest differs (roles, groups or metadata edited "
                      "by hand); use `source set-role|set-group`")
    _check_roles(reg, corpus)
    # A manifest built on the old pin is void: its witness judged a corpus that no longer exists, and its
    # verdict could re-lock a claim this recheck reopens. Voiding (not refusing) avoids the deadlock where
    # ingest refuses on drift and recheck refuses on the outstanding manifest.
    voided = list(fs.outstanding(reg.flow))
    for sha in voided:
        reg.flow["manifests"][sha].update(status=fs.VOID, voided_at=now(), void_reason="corpus-recheck")
    results = {cid: recheck_claim(reg, corpus, c) for cid, c in sorted(reg.claims.items())
               if c.get("status") == STATUS_ACTIVE}
    reopened = {cid for cid, (status, _, _) in results.items() if status == REOPENED}
    for cid, (status, _, update) in results.items():
        if update:
            reg.apply_recheck(cid, update, status == REOPENED)
    old = {k: pin.get(k) for k in ("manifest_sha256", "content_sha", "stable_content_sha", "version")}
    reg.pin_corpus(corpus)
    reg.pin_event("corpus-recheck", old=old)
    tainted = _tainted(reg, reopened)
    closed_before = {p for p in reg.flow.get("phases") or {} if fs.phase_closed(reg.flow, p)}
    carried, released = [], []
    # Asks never carry a lock the corpus can move (their hash is corpus-independent): LOCKABLE_KINDS.
    for kind in LOCKABLE_KINDS:
        for iid, item in reg.item_map(kind).items():
            lock = item.get("lock")
            if not lock:
                continue
            if iid in tainted:
                reg.set_lock(item, None, "corpus-recheck: reopened")
                released.append(iid)
            elif not is_locked(item):
                # Only a recheck leaves a stale lock in place: every other mutation releases it first
                # (_guard_lock, _record). So a stale, untainted lock here was moved by this recheck alone.
                if ws.valid_notebook(reg.data.get("notebook")):    # anchored before the save (T-0002-c-1)
                    ws.record_carry_anchor(reg.data["notebook"], iid, lock.get("verdict"), lock.get("locked_hash"),
                                           item["hash"])
                reg.set_lock(item, dict(lock, locked_hash=item["hash"], carried={
                    "from": lock.get("locked_hash"), "by": "corpus-recheck", "at": now()}), "corpus-recheck: clean")
                carried.append(iid)
    for cid in reopened:
        fs.mark_reopened(reg.flow, cid, results[cid][1])
    # A released lock inside a CLOSED phase reopened it (Registry.set_lock): the corpus, not a witness, did.
    reopened_phases = sorted(p for p in closed_before if not fs.phase_closed(reg.flow, p))
    summary = {"claims": len(results), "clean": sum(1 for s, _, _ in results.values() if s == CLEAN),
               "reopened": sorted(reopened), "carried": carried, "released": released,
               "problems": {cid: results[cid][1] for cid in sorted(reopened)},
               "stable_unchanged": m.get("stable_content_sha") == old["stable_content_sha"],
               "voided_manifests": [s[:12] for s in voided], "reopened_phases": reopened_phases}
    reg.flow_event("recheck-locks", reopened=sorted(reopened), carried=len(carried), released=len(released),
                   voided=voided, reopened_phases=reopened_phases)
    return summary
