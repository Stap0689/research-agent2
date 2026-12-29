#!/usr/bin/env python3
"""evidence_transcript.py -- what a witness subagent's own transcript proves (plan 0002 Phase C3; Phase D adds
the SubagentStop payload cross-checks and the sibling scan; plan 0005 A2 the tool calls a proof of read is judged
from, and A5 the spawn model and the observed model).

`verdict ingest --agent ID` and the SubagentStop recorder never take a verdict from the actor: they read
Claude Code's files for that agent and nothing else. The pattern is copied (never imported) from solis
`calibrate_witness.examine_stop`:

  <TRANSCRIPTS>/<slug>/<session>/subagents/agent-<id>.jsonl    the witness's sidechain
  <TRANSCRIPTS>/<slug>/<session>/subagents/agent-<id>.meta.json  agentType, toolUseId
  <TRANSCRIPTS>/<slug>/<session>.jsonl                          the parent session (its Agent call)

Hard refusals (`Refused`: this is no witness at all, nothing is recorded): no or several transcripts for
the id, a symlink in any path component (every open walks from TRANSCRIPTS with O_NOFOLLOW on each
component, T-0002-c-6), the agent is not an Explore subagent, the records are not a sidechain, no first
prompt, an Explore agent definition that could shadow the built-in (T-0002-c-9). Soft refusals (recorded on
the run as `refused`; ingest records them as a FAIL once the prompt is proven to be the exact render): the
payload's paths or final message do not match the files, the parent session holds no plain Explore Agent
call with this prompt (an effort or isolation override is one; a `model` is judged against the run's witness
model pin at ingest), the final record is not a finished text answer, or that answer carries no verdict object. The parent transcript is scanned line by line with no size
cap (T-0002-c-7); the cap applies to the sidechain and its meta.

TRANSCRIPTS is fixed (home from the password database, no environment override): pointing ingest at
a hand-built transcript tree would be a forged verdict. Tests patch the module attribute.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

from evidence_io import Refused, decode

TRANSCRIPTS = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "projects"
AGENTS_DIRS = (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "agents",)   # user agent definitions
AGENT_RE = re.compile(r"[0-9a-z]{6,40}")
FINISHED_STOPS = (None, "end_turn")            # a finished text record (Opus 5.5 omits stop_reason)
HANDBACK_TOOL = "SubagentHandback"             # the tool a subagent may end on instead of a text message (G7 E1)
_CLI = object()                                # `reported` when the CLI reads a transcript with no SubagentStop payload
SPAWN_KEYS = frozenset({"subagent_type", "description", "prompt", "run_in_background"})
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
PEEK_BYTES = 1 << 20
SIBLING_SLACK_S = 120.0                        # a sibling's file may be stamped slightly before the manifest's built_at


# How a witness stopped (plan 0004 A4, d-9 / d-6): with a verdict JSON, on a procedural problem (a soft refusal: no
# final answer, no verdict object, no proof of read, a spawn off the pin, a payload mismatch), or killed by the infrastructure (the last turn
# record is Claude Code's own API-error message: a budget cap, an overload). Only the last is no judgment at all.
STOP_VERDICT, STOP_PROCEDURAL, STOP_INFRA = "VERDICT", "PROCEDURAL", "INFRA_STOP"
TURN_TYPES = ("user", "assistant")


@dataclass
class WitnessRun:
    """One stopped witness, as its own files show it. `refused` names the soft refusal that makes it a
    recorded FAIL; then `verdict` is empty. `stop_class` is STOP_VERDICT, STOP_PROCEDURAL or STOP_INFRA."""
    agent_id: str
    session: str
    prompt: str
    answer: str
    verdict: dict
    started: Optional[str]
    transcript_sha256: str
    prompt_sha256: str
    refused: Optional[str] = None
    cwd: Optional[str] = None
    tool_calls: List["ToolCall"] = field(default_factory=list)       # Bash and Read calls with what came back (A2)
    spawn_model: Optional[str] = None                                 # the `model` the parent's Agent call carried (A5)
    model_observed: Optional[str] = None                              # the model the sidechain's records name (A5)
    models_observed: Dict[str, int] = field(default_factory=dict)     # every model they name, with its record count
    usage: Dict[str, Optional[int]] = field(default_factory=dict)     # what the transcript says the witness cost (`usage`)
    stop_class: str = STOP_VERDICT
    transcript_mtime: Optional[float] = None                          # the sidechain's mtime (a sibling's quiet time)
    infra_error: Optional[str] = None                                 # the infrastructure error an INFRA_STOP died on
    reread_of: Optional[str] = None                                   # the refused job this run re-reads (plan 0006 K)


class Unreadable(Refused):
    """A witness transcript whose records cannot be read (corrupt or half-written JSON, a record that is no object,
    over the size cap): the one refusal a STEER `release-witness` may pass over (plan 0004 A4; pyreview A Security-Ops
    and Correctness). A symlink, a shadowing Explore definition, a non-Explore agent or a non-sidechain transcript is
    an integrity signal and stays a plain Refused: a hard stop that only the user's hands can clear."""


class _Soft(Exception):
    """A refusal recorded on the run (the witness stopped on its way to a verdict)."""


# --------------------------------------------------------------------------- opening files without following links


def _open_nofollow(path: Path) -> int:
    """Open a file under TRANSCRIPTS by walking every component from the TRANSCRIPTS directory fd with
    O_NOFOLLOW: no symlinked slug, session dir or file can be substituted between the lexical check and the
    read (T-0002-c-6). Returns the fd; the caller closes it."""
    try:
        rel = path.relative_to(TRANSCRIPTS)
    except ValueError:
        raise Refused(f"witness file {path.name} is outside {TRANSCRIPTS}") from None
    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    try:
        fd = os.open(str(TRANSCRIPTS), dir_flags)
    except OSError as exc:
        raise Refused(f"transcripts root {TRANSCRIPTS} is unreadable ({exc})") from exc
    try:
        parts = list(rel.parts)
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW if last else dir_flags
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise Refused(f"witness file {path.name} is unreadable or behind a symlink ({part}: {exc})") from exc
            os.close(fd)
            fd = nxt
        return fd
    except Refused:
        os.close(fd)
        raise


def _read_once(path: Path) -> bytes:
    """One no-follow read, so the parse and the stored sha see the same bytes (capped: sidechain, meta)."""
    fd = _open_nofollow(path)
    try:
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(MAX_TRANSCRIPT_BYTES + 1)
    except OSError as exc:
        raise Refused(f"witness file {path.name} is unreadable ({exc})") from exc
    if len(data) > MAX_TRANSCRIPT_BYTES:
        raise Unreadable(f"witness file {path.name} exceeds {MAX_TRANSCRIPT_BYTES} bytes")
    return data


def _iter_lines(path: Path) -> Iterator[str]:
    """The lines of a (possibly very large) transcript, streamed from a no-follow open: the parent session
    transcript is never read whole (T-0002-c-7)."""
    fd = _open_nofollow(path)
    with os.fdopen(fd, "rb") as fh:
        for raw in fh:
            yield decode(raw)


def _records(data: bytes, name: str) -> List[dict]:
    try:
        recs = [json.loads(line) for line in decode(data).splitlines() if line.strip()]
    except (UnicodeDecodeError, ValueError) as exc:
        raise Unreadable(f"witness transcript {name} is unreadable ({exc})") from exc
    if not all(isinstance(r, dict) for r in recs):
        raise Unreadable(f"witness transcript {name} holds a record that is not an object")
    return recs


def _blocks(rec: dict) -> List[dict]:
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _texts(message: object) -> str:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _first_prompt(recs: List[dict]) -> str:
    first = recs[0] if recs else {}
    return _texts(first.get("message")) if first.get("type") == "user" else ""


def _peek_first(path: Path) -> Optional[dict]:
    """The first record of a subagent transcript from its first line only. Decides silence or ordering, never
    a verdict, so it may follow a symlink: a symlinked witness transcript is then refused out loud by the
    no-follow reads."""
    try:
        with open(str(path), "rb") as fh:
            rec = json.loads(decode(fh.readline(PEEK_BYTES)))
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return rec if isinstance(rec, dict) else None


def peek_prompt(path: Path) -> str:
    """The first prompt of a subagent transcript: the cheap test that tells a witness from any other Explore
    stop (see `_peek_first`)."""
    rec = _peek_first(path)
    return _first_prompt([rec]) if rec else ""


# --------------------------------------------------------------------------- the three files


def transcript_files(agent_id: str) -> Tuple[Path, Path, Path]:
    """(sidechain transcript, its meta, the parent session transcript), each a real file under TRANSCRIPTS."""
    if not AGENT_RE.fullmatch(agent_id or ""):
        raise Refused(f"--agent {agent_id!r} is not an agent id (the Agent tool returns it)")
    hits = sorted(h for h in TRANSCRIPTS.glob(f"*/*/subagents/agent-{agent_id}.jsonl") if _lexical(h))
    if len(hits) != 1:
        raise Refused(f"expected one transcript for agent {agent_id} under {TRANSCRIPTS}, found {len(hits)}; "
                      "an ingest without the witness's own transcript is refused")
    sidechain = hits[0]
    meta = sidechain.parent / f"agent-{agent_id}.meta.json"
    session_dir = sidechain.parent.parent
    parent = session_dir.parent / f"{session_dir.name}.jsonl"
    for p in (sidechain, meta, parent):
        if not p.is_file() or not _lexical(p):
            raise Refused(f"witness file {p.name} is missing, behind a symlink or outside {TRANSCRIPTS}")
    return sidechain, meta, parent


def _lexical(p: Path) -> bool:
    """True when the path resolves to exactly where its spelling says under TRANSCRIPTS: no symlink in
    any component. A cheap pre-check; the opens re-prove it component by component."""
    root = TRANSCRIPTS.resolve()
    try:
        rel = p.relative_to(TRANSCRIPTS)
    except ValueError:
        return False
    return p.resolve() == root.joinpath(*rel.parts)


class _Spawn(NamedTuple):
    prompt: str
    model: Optional[str]
    extra_keys: List[str]


def _spawn_call(parent: Path, tool_use: str) -> Optional[_Spawn]:
    """The parent session's Explore Agent call behind this tool_use id: its prompt, its `model` and the keys beyond
    SPAWN_KEYS and `model`. Any such key (an effort or isolation override, anything else) is refused by the caller:
    it would hand the run a different witness. Whether a `model` is allowed depends on the run's witness model pin,
    which only the registry knows (`evidence_verdict._model_problem`, plan 0005 A5)."""
    if not tool_use:
        return None
    with closing(_iter_lines(parent)) as lines:
        return _find_spawn(lines, tool_use)


def _find_spawn(lines: Iterator[str], tool_use: str) -> Optional[_Spawn]:
    for line in lines:
        if tool_use not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        for b in _blocks(rec) if isinstance(rec, dict) else []:
            inp = b.get("input")
            if (isinstance(inp, dict) and b.get("type") == "tool_use" and b.get("id") == tool_use
                    and inp.get("subagent_type") == "Explore" and isinstance(inp.get("prompt"), str)):
                model = inp.get("model")
                return _Spawn(inp["prompt"], str(model) if model is not None else None,
                              sorted(set(inp) - SPAWN_KEYS - {"model"}))
    return None


MODEL_ID_RE = re.compile(r"[A-Za-z0-9._\[\]-]{1,64}")


def models_observed(recs: List[dict]) -> Dict[str, int]:
    """{model id: assistant records naming it} (plan 0005 A5), Claude Code's `<synthetic>` error records aside; an id
    that is not a plain model name counts as `unknown` (it is printed in the Accountability Record)."""
    seen: Counter = Counter()
    for r in recs:
        message = r.get("message") if r.get("type") == "assistant" else None
        model = message.get("model") if isinstance(message, dict) else None
        if model and model != "<synthetic>":
            seen[str(model) if MODEL_ID_RE.fullmatch(str(model)) else "unknown"] += 1
    return dict(seen)


def model_observed(models: Dict[str, int]) -> Optional[str]:
    """The model the witness ran on: the one most of its records name. None when no record names one (the harness)."""
    return max(models, key=lambda k: (models[k], k)) if models else None


def _handback(rec: Optional[dict]) -> Optional[str]:
    """The message a `SubagentHandback` tool call carries, or None (plan 0006 K, G7 E1, 2026-11-07): Claude Code ended
    every subagent of the G7 session on that call instead of a final text message, with the output JSON in its
    `message` input, and the recorder refused all eight ASK shards (773,011 subagent tokens) as "ended on a tool call".
    The handback is the final answer when it is the record's one tool call and carries a non-empty string."""
    uses = [b for b in _blocks(rec or {}) if b.get("type") == "tool_use"]
    if len(uses) != 1 or uses[0].get("name") != HANDBACK_TOOL:
        return None
    inp = uses[0].get("input")
    msg = inp.get("message") if isinstance(inp, dict) else None
    return msg if isinstance(msg, str) and msg.strip() else None


def _answer_text(rec: dict) -> str:
    """What an assistant record answers with: its handback message, else its text."""
    return _handback(rec) or _texts(rec.get("message"))


def _final_answer(recs: List[dict], reported: object) -> str:
    """The last assistant record, proven finished: a `SubagentHandback` call's message (the harness's own receipt
    follows it as a tool_result, not a turn of the witness; the stop's `last_assistant_message` carries no text for it,
    so nothing is cross-checked and the transcript hash binds the answer as it binds a text one), else text with no
    tool call and stop_reason end_turn or absent, equal to the `last_assistant_message` a SubagentStop reported
    (`_CLI` when the CLI reads the transcript with no payload)."""
    final = next((r for r in reversed(recs) if r.get("type") == "assistant"), None)
    handback = _handback(final)
    if handback is not None:
        return handback
    message = (final or {}).get("message") or {}
    text = _texts(message)
    if (final is None or not text.strip() or any(b.get("type") == "tool_use" for b in _blocks(final))
            or message.get("stop_reason") not in FINISHED_STOPS):
        raise _Soft("the witness has no completed final answer (stopped early or ended on a tool call)")
    if reported is not _CLI:
        if not isinstance(reported, str):
            raise _Soft("the stop reported no final message to check the transcript against")
        if text.strip() != reported.strip():
            raise _Soft("the transcript's final answer is not the one the stop reported")
    return text


def transcript_state(agent_id: str) -> Tuple[Optional[str], Optional[float]]:
    """(sha256, mtime) of an agent's sidechain transcript, read without parsing: what a release-witness death records
    and the quiet time an unreadable sibling must show. (None, None) when it cannot be found or read."""
    hits = sorted(h for h in TRANSCRIPTS.glob(f"*/*/subagents/agent-{agent_id}.jsonl") if _lexical(h))
    if len(hits) != 1:
        return None, None
    try:
        return hashlib.sha256(_read_once(hits[0])).hexdigest(), hits[0].stat().st_mtime
    except (Refused, OSError):
        return None, None


def infra_error(recs: List[dict]) -> Optional[str]:
    """The infrastructure error a witness died on, or None (plan 0004 A4; risk R2: only Claude Code's own API-error
    record as the LAST turn record counts, so a witness that stopped for its own reasons stays PROCEDURAL). The G2 dead
    witness (2f47b8d99ca4) ends on an assistant record with `isApiErrorMessage: true`, `apiErrorStatus: 422` and the
    text "API Error: 422 Budget has been exceeded ...", after `api-request` records that are no turn."""
    last = next((r for r in reversed(recs) if r.get("type") in TURN_TYPES), None)
    if not last or last.get("type") != "assistant" or last.get("isApiErrorMessage") is not True:
        return None
    text = " ".join(_texts(last.get("message")).split())
    status = last.get("apiErrorStatus")
    # pyreview A Security-Ops: only a transport or budget error is the infrastructure's (a model content refusal,
    # "... can't help with this", is the witness's answer to its input and would loop retries forever), and a witness
    # whose transcript already holds a verdict-shaped answer before the error had judged: neither is a free retry.
    if not (status in INFRA_STATUSES or INFRA_TEXT_RE.search(text)):
        return None
    if any(_verdict_shaped(_answer_text(r)) for r in recs
           if r is not last and r.get("type") == "assistant" and not r.get("isApiErrorMessage")):
        return None
    return (text or f"API error {status if status is not None else last.get('error')}")[:300]


# What an infrastructure error looks like (measured in the local transcripts 2026-11-02: 422 "Budget has been exceeded",
# "Can't reach the API server", "Connection lost mid-response", "Your computer went to sleep mid-response").
INFRA_STATUSES = frozenset({408, 409, 422, 429, 500, 502, 503, 504, 529})
INFRA_TEXT_RE = re.compile(r"budget|rate.?limit|overloaded|can.t reach|connection|timed? ?out|went to sleep|network",
                           re.IGNORECASE)


def _verdict_shaped(text: str) -> bool:
    """Whether an assistant text is a verdict JSON object (one that names a manifest)."""
    try:
        return "manifest_sha" in verdict_json(text)
    except _Soft:
        return False


def verdict_json(answer: str) -> dict:
    """The verdict JSON the final message carries: one object, bare or inside a ```json fence, and since plan
    0004 Phase C tolerant of prose around it.

    **Why surrounding prose is safe to strip (G3, 2026-11-03).** The refusal this tolerance replaces was failing
    closed on progress, against the flow's own rule. A verdict's provenance does not rest on the message having no
    preamble: it rests on the `nonce` and `manifest_sha` the object carries (only the brief hands those out), on the
    transcript hash, and on the brief / recheck echoes, every one of which the caller checks after this parse. A
    witness that graded its whole scope correctly and then wrote one sentence before its JSON had the entire run
    discarded five times over, for 463,170 subagent tokens and zero graded items, while the actor is forbidden to
    tell it otherwise (the prompt goes verbatim). Nothing here lets the actor supply or edit a verdict: the bytes
    parsed are still only the witness's own.

    **What stays strict.** Exactly one object may be a candidate. More than one fenced block, or an object that
    carries no `manifest_sha`, is still refused, so nothing outside the object can stand in for part of it."""
    text = answer.strip()
    # 1. The whole message is the object (plan 0006 J, A-16: this ran after the fence count, so a bare object whose
    #    note quoted two code fences was refused as "2 fenced blocks").
    try:
        whole = json.loads(text)
    except ValueError as exc:
        last_exc: Optional[ValueError] = exc
    else:
        if not isinstance(whole, dict):
            raise _Soft("the witness's final message is JSON but not an object")
        return whole
    # 2. Fenced blocks holding an object, the language tag in any case or absent (A-16: ```JSON was refused). Two blocks
    #    holding different objects are still refused: nothing outside one object stands in for part of it.
    fenced = []
    for block in re.findall(r"```[A-Za-z]*[ \t]*\r?\n?(.*?)```", text, re.S):
        try:
            data = json.loads(block.strip())
        except ValueError as exc:
            last_exc = exc
            continue
        if isinstance(data, dict) and data not in fenced:
            fenced.append(data)
    if len(fenced) > 1:
        raise _Soft(f"the witness's final message carries {len(fenced)} fenced JSON objects, not one verdict object")
    if fenced:
        return fenced[0]
    # 3. A bare object after prose (A-16: a brace in the prose before the object defeated the first-{ .. last-} cut):
    #    decode from each `{` in turn; the first object naming `manifest_sha` wins, else the first object.
    decoder = json.JSONDecoder()
    found: List[dict] = []
    for m in list(re.finditer(r"\{", text))[:200]:
        try:
            data, _ = decoder.raw_decode(text, m.start())
        except ValueError as exc:
            last_exc = exc
            continue
        if isinstance(data, dict):
            if "manifest_sha" in data:
                return data
            found.append(data)
    if found:
        return found[0]
    raise _Soft(f"the witness's final message carries no verdict JSON object ({last_exc})") from last_exc


USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def usage(recs: List[dict]) -> Dict[str, Optional[int]]:
    """What the sidechain's assistant records say the witness cost (plan 0003 C5): the four usage fields summed once per
    API request (the message id, else `requestRef`, names it; the LAST record of a request wins, because transcripts
    before 2026-10-26 carry streaming snapshots whose output count grows across the records of one request, while later
    ones repeat the final usage on every record), the request count, and `subagent_tokens`, the last turn's whole
    context (input + cache creation + cache read + output). That last figure is the one Claude Code's task notification
    reports and the one the G1 log tallied (measured 2026-10-29 on the 46 G1 witnesses: exact on 41, within 140 tokens
    on 5), so it is what `report` sums against G1's 2.75M. A transcript with no usage fields (the test harness) sums to
    zero and reports `subagent_tokens` None; a non-integer field counts as zero, never as an error."""
    per_request: Dict[object, dict] = {}
    last: Optional[dict] = None
    for i, r in enumerate(recs):
        if r.get("type") != "assistant":
            continue
        message = r.get("message") or {}
        u = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(u, dict):
            continue
        per_request[message.get("id") or r.get("requestRef") or i] = u
        last = u
    out: Dict[str, Optional[int]] = {k: sum(_count(u.get(k)) for u in per_request.values()) for k in USAGE_KEYS}
    out["requests"] = len(per_request)
    out["subagent_tokens"] = sum(_count(last.get(k)) for k in USAGE_KEYS) if last else None
    return out


def _count(value: object) -> int:
    """A usage field as an integer; anything that is not one (a string, a bool, None) counts as zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# --------------------------------------------------------------------------- what the witness's tools returned (A2)


@dataclass
class ToolCall:
    """One Bash or Read call of the witness with what came back: `output` is the text of a call that ran (a non-error
    result, or an error result whose first line is Claude Code's `Exit code N`, that line removed), None for a call
    that never ran (a hook block, a refused read) or never returned."""
    name: str
    command: str
    file_path: str
    output: Optional[str]


@dataclass
class Invocation:
    """A Bash call that ran `evidence.py <verb> --manifest <sha12>` (`fs.invocation_re`), with its output and, when
    Claude Code persisted that output and the witness read the saved file back, the file's text as Read returned it
    (line-number prefixes stripped, offset chunks joined by line number)."""
    verb: str
    command: str
    output: str
    persisted: Optional[str] = None
    persisted_size: Optional[str] = None
    read_back: Optional[str] = None


EXIT_LINE_RE = re.compile(r"Exit code \d+\n?")
PERSISTED_RE = re.compile(r"<persisted-output>\s*Output too large \(([^)\n]*)\)\. Full output saved to: ([^\n]+)")
READ_LINE_RE = re.compile(r"\s*(\d+)(?:\t|→)(.*)")


def _result_text(block: dict) -> str:
    body = block.get("content")
    return body if isinstance(body, str) else "\n".join(str(x.get("text", "")) for x in body or [] if isinstance(x, dict))


def tool_calls(recs: List[dict]) -> List[ToolCall]:
    """Every Bash and Read call in the sidechain, in order, paired with what its tool_result says came back."""
    uses: Dict[str, ToolCall] = {}
    order: List[str] = []
    for r in recs:
        if r.get("type") != "assistant":
            continue
        for b in _blocks(r):
            if b.get("type") == "tool_use" and b.get("name") in ("Bash", "Read") and b.get("id"):
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                uses[str(b.get("id"))] = ToolCall(str(b["name"]), str(inp.get("command") or ""),
                                                  str(inp.get("file_path") or ""), None)
                order.append(str(b.get("id")))
    for r in recs:
        if r.get("type") != "user":
            continue
        for b in _blocks(r):
            call = uses.get(str(b["tool_use_id"])) if b.get("type") == "tool_result" and b.get("tool_use_id") else None
            if call is not None:
                call.output = _ran_output(b)
    return [uses[i] for i in order]


def _ran_output(block: dict) -> Optional[str]:
    """A tool_result's text when the call ran: a non-error result, or an error result opening with Claude Code's
    `Exit code N` (a CHANGED recheck exits 4), that line removed. None for a hook block or a failed read."""
    text = _result_text(block)
    if not block.get("is_error"):
        return text
    exited = EXIT_LINE_RE.match(text)
    return text[exited.end():] if exited else None


def _read_back(calls: List[ToolCall], path: str) -> Optional[str]:
    """The text of `path` as the witness's Read calls returned it, lines placed by their numbers (None when it never
    read the file). Lines Read did not return are simply absent, so a page they cut fails its footer hash."""
    lines: Dict[int, str] = {}
    read = False
    for c in calls:
        if c.name != "Read" or c.file_path != path or c.output is None:
            continue
        read = True
        for raw in c.output.splitlines():
            mt = READ_LINE_RE.fullmatch(raw)
            if mt:
                lines[int(mt.group(1))] = mt.group(2)
    return "\n".join(lines[k] for k in sorted(lines)) if read else None


def invocations(calls: List[ToolCall], verb: str, sha12: str, session: str) -> List[Invocation]:
    """Every Bash call that ran `evidence.py <verb> --manifest <sha12>` and returned output (plan 0005 A2: the
    command's spelling is irrelevant; what its output carries is the proof). Its output counts as persisted only when
    it opens with Claude Code's `<persisted-output>` preview naming a file under this witness's own session
    `tool-results/` (pyreview Phase A: brief text the actor wrote could otherwise name a read-back path)."""
    from evidence_flow_state import invokes  # noqa: PLC0415 -- see sibling_witnesses
    out = []
    for c in calls:
        if c.name != "Bash" or c.output is None or not invokes(c.command, verb, sha12):
            continue
        inv = Invocation(verb, c.command, c.output)
        persisted = PERSISTED_RE.match(c.output.lstrip())
        if persisted and _own_tool_result(persisted.group(2).strip(), session):
            inv.persisted_size, inv.persisted = persisted.group(1), persisted.group(2).strip()
            inv.read_back = _read_back(calls, inv.persisted)
        out.append(inv)
    return out


def _own_tool_result(path: str, session: str) -> bool:
    """Whether `path` is a file in `<session>/tool-results/`, where Claude Code saves this witness's persisted output."""
    parts = Path(path).parts
    return len(parts) >= 3 and parts[-2] == "tool-results" and parts[-3] == session and ".." not in parts


def _explore_shadowed(cwd: Optional[str]) -> Optional[str]:
    """A user or project agent definition named Explore could shadow the built-in and hand the run a weaker
    witness (T-0002-c-9): refuse while one exists."""
    dirs = list(AGENTS_DIRS) + ([Path(cwd) / ".claude" / "agents"] if cwd else [])
    for d in dirs:
        try:
            names = [p.name for p in d.iterdir()] if d.is_dir() else []
        except OSError:
            names = []
        hit = next((n for n in names if n.lower() in ("explore.md", "explore.yaml", "explore.yml", "explore.json")), None)
        if hit:
            return str(d / hit)
    return None


class _Sidechain(NamedTuple):
    """One witness's files, proven an Explore sidechain with a first prompt (`_load_sidechain`)."""
    path: Path
    parent: Path
    meta: dict
    raw: bytes
    recs: List[dict]
    prompt: str
    cwd: Optional[str]


def _load_sidechain(agent_id: str) -> _Sidechain:
    """The witness's sidechain, meta and parent session, or Refused: not an Explore agent, not a sidechain, no first
    prompt, or an Explore definition that could shadow the built-in (T-0002-c-9). Unreadable records raise Unreadable."""
    sidechain, meta_path, parent = transcript_files(agent_id)
    try:
        meta = json.loads(decode(_read_once(meta_path)))
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or meta.get("agentType") != "Explore":
        got = meta.get("agentType") if isinstance(meta, dict) else None
        raise Refused(f"agent {agent_id} is {got!r}, not an Explore witness")
    raw = _read_once(sidechain)
    recs = _records(raw, sidechain.name)
    flags = [r.get("isSidechain") for r in recs if "isSidechain" in r]
    if not recs or not flags or not all(f is True for f in flags):
        raise Refused(f"agent {agent_id}'s transcript is not a subagent sidechain")
    prompt = _first_prompt(recs)
    if not prompt.strip():
        raise Refused(f"agent {agent_id}'s transcript opens with no prompt")
    cwd = next((str(r["cwd"]) for r in recs if isinstance(r.get("cwd"), str)), None)
    shadow = _explore_shadowed(cwd)
    if shadow:
        raise Refused(f"an agent definition named Explore exists at {shadow}; it could shadow the built-in witness. "
                      "Remove it before any verdict is read")
    return _Sidechain(sidechain, parent, meta, raw, recs, prompt, cwd)


def _check_payload(payload: Optional[dict], sc: _Sidechain) -> None:
    """The SubagentStop payload's paths and final message must name these files (the CLI passes no payload)."""
    if payload is None:
        return
    if Path(str(payload.get("agent_transcript_path"))).resolve() != sc.path.resolve():
        raise _Soft("the stop's agent_transcript_path is not the agent's transcript")
    if Path(str(payload.get("transcript_path"))).resolve() != sc.parent.resolve():
        raise _Soft("the stop's transcript_path is not the session that spawned the agent")
    # the final message is checked by `_final_answer`, which knows whether the transcript ends on a handback (G7 E1)


def _classify_stop(run: WitnessRun, sc: _Sidechain, payload: Optional[dict]) -> None:
    """Set the run's stop class (plan 0004 A4): STOP_INFRA when, after the payload and spawn checks, the last turn
    record is an infrastructure error (`infra_error`); STOP_PROCEDURAL on any soft refusal; else STOP_VERDICT with
    the final answer and its verdict JSON."""
    try:
        _check_payload(payload, sc)
        spawn = _spawn_call(sc.parent, str(sc.meta.get("toolUseId") or ""))
        if spawn is None or spawn.prompt != sc.prompt:
            raise _Soft(f"agent {run.agent_id}'s parent session holds no Explore Agent call that gave it this prompt")
        run.spawn_model = spawn.model
        if spawn.extra_keys:
            raise _Soft(f"the witness was spawned with {', '.join(spawn.extra_keys)}: a witness runs as the plain Agent "
                        "call spawns it, never with an effort or isolation override")
        died = infra_error(sc.recs)
        if died is not None:              # proven a witness, then killed by the infrastructure: no judgment at all
            run.stop_class, run.infra_error, run.refused = STOP_INFRA, died, f"infrastructure stop: {died}"
            return
        run.answer = _final_answer(sc.recs, payload.get("last_assistant_message") if payload is not None else _CLI)
        run.verdict = verdict_json(run.answer)
    except _Soft as exc:
        run.refused = str(exc)
        run.stop_class = STOP_PROCEDURAL


def read_witness(agent_id: str, payload: Optional[dict] = None) -> WitnessRun:
    """Everything one stopped witness proves, from Claude Code's files alone. `payload` is the SubagentStop
    input (the recorder passes it; the CLI passes none): its paths and final message must match the files. The run
    carries its stop class (`_classify_stop`)."""
    sc = _load_sidechain(agent_id)
    run = WitnessRun(agent_id=agent_id, session=sc.path.parent.parent.name, prompt=sc.prompt, answer="", verdict={},
                     started=sc.recs[0].get("timestamp"), transcript_sha256=hashlib.sha256(sc.raw).hexdigest(),
                     prompt_sha256=hashlib.sha256(sc.prompt.encode("utf-8")).hexdigest(), cwd=sc.cwd,
                     tool_calls=tool_calls(sc.recs), usage=usage(sc.recs), models_observed=models_observed(sc.recs))
    run.model_observed = model_observed(run.models_observed)
    try:
        run.transcript_mtime = sc.path.stat().st_mtime
    except OSError:
        run.transcript_mtime = None
    _classify_stop(run, sc, payload)
    return run


# --------------------------------------------------------------------------- siblings (verdict shopping, T-0002-c-2)


def sibling_witnesses(prompt: str, since_iso: Optional[str]) -> List[Tuple[str, str]]:
    """Every Explore subagent transcript under TRANSCRIPTS that opens with this prompt (compared through
    `prompt_key`, the same normalisation as the exact-render check): [(agent id, first record timestamp)],
    earliest first. Files stamped before `since_iso` (the manifest's build time, with slack) are skipped
    unread; a sidechain whose meta is not an Explore agent is no witness and never blocks one. Used so that an
    actor who spawned two witnesses on one manifest cannot ingest the one it prefers: the earliest-started
    witness is the manifest's verdict."""
    from evidence_flow_state import prompt_key  # noqa: PLC0415 -- flow_state imports nothing above io/text/schema
    since = _epoch(since_iso) - SIBLING_SLACK_S if since_iso else None
    want = prompt_key(prompt)
    out = []
    for p in TRANSCRIPTS.glob("*/*/subagents/agent-*.jsonl"):
        try:
            if since is not None and p.stat().st_mtime < since:
                continue
        except OSError:
            continue
        first = _peek_first(p)
        if first is None or prompt_key(_first_prompt([first])) != want or not _lexical(p):
            continue
        m = re.fullmatch(r"agent-([0-9a-z]{6,40})\.jsonl", p.name)
        if not m or not _is_explore(p.with_name(f"agent-{m.group(1)}.meta.json")):
            continue
        out.append((m.group(1), str(first.get("timestamp") or "")))
    return sorted(out, key=lambda t: (t[1], t[0]))


def _is_explore(meta_path: Path) -> bool:
    try:
        meta = json.loads(decode(_read_once(meta_path)))
    except (Refused, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("agentType") == "Explore"


def _epoch(iso: str) -> float:
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
