#!/usr/bin/env python3
"""PreToolUse gate: block notebooklm ask until pre-Q&A requirements are met.

Intercepts Bash tool calls that ask a notebook (every spelling the research-agent token detector finds,
including the evidence flow's `evidence.py ask`; the old regex is the fallback) and checks EVERY asked
notebook's entry in notebook-index.json for:
  1. Phase-0 scope recorded (central_question + output_mode)
  2. Persona configured for the notebook
  3. Source tier audit completed with no hard-rejects remaining

Fail semantics (the fix for the rogue-session hole):
  - Index missing/unreadable (infrastructure failure) -> FAIL OPEN (exit 0).
  - Index readable but notebook NOT registered, or registered but any check
    unmet -> FAIL CLOSED (deny). Previously an unregistered notebook exited 0,
    so a session that registered its notebook late (or never) got zero
    enforcement -- exactly how R3 asked before recording persona/audit.
  A new notebook is auto-registered as a stub at `notebooklm create` time by
  research-persona-observer.py, so a compliant flow always has an entry to fill.

Gate does NO network calls -- reads pre-computed state only (<10ms).
Index path override: RESEARCH_NOTEBOOK_INDEX (defaults to the library path).

Env overrides:
  HARNESS_QA_GATE_OVERRIDE=1    -- bypass all checks for one call
  HARNESS_QA_SCOPE_OVERRIDE=1   -- bypass Phase-0 scope check only
  HARNESS_QA_PERSONA_OVERRIDE=1 -- bypass persona check only
  HARNESS_QA_AUDIT_OVERRIDE=1   -- bypass audit check only
  HARNESS_QA_CORPUS_OVERRIDE=1  -- bypass Tier 1-3 corpus-minimum check only
"""

from __future__ import annotations

import json
import os
import pwd
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Match notebooklm ask only as a command invocation (start of string or after
# a shell separator), not when it appears inside quoted arguments to other commands.
NOTEBOOKLM_ASK_RE = re.compile(r"(?:^|[;&|]\s*|\$\(\s*)notebooklm\s+ask\b")
NOTEBOOK_FLAG_RE = re.compile(r"(?:--notebook|-n)\s+([0-9a-f-]{8,})")

NOTEBOOK_INDEX_PATH = Path(
    os.environ.get(
        "RESEARCH_NOTEBOOK_INDEX",
        str(Path.home() / "projects" / "research-agent" / "observability" / "notebook-index.json"),
    )
)

CONTEXT_CANDIDATES = [
    Path.home() / ".notebooklm" / "context.json",
    Path.home() / ".config" / "notebooklm" / "context.json",
]


def extract_notebook_id(command: str) -> str | None:
    """Parse --notebook / -n <ID> from the bash command string.
    Falls back to reading notebooklm context file if not found."""
    m = NOTEBOOK_FLAG_RE.search(command)
    if m:
        return m.group(1)
    for ctx_path in CONTEXT_CANDIDATES:
        if ctx_path.is_file():
            try:
                ctx = json.loads(ctx_path.read_text())
                nb_id = ctx.get("notebook_id") or ctx.get("active_notebook")
                if nb_id:
                    return nb_id
            except (json.JSONDecodeError, OSError):
                continue
    return None


def load_notebook_entry(notebook_id: str) -> tuple[str, dict | None]:
    """Load the notebook entry from notebook-index.json by ID.

    Returns (status, entry):
      ("error", None)  -> index missing or unreadable. Caller FAILS OPEN
                          (do not block on infrastructure failure).
      ("ok", None)     -> index is readable but the notebook is NOT registered.
                          Caller FAILS CLOSED (this is the unverified state that
                          let rogue sessions ask before recording persona/audit).
      ("ok", entry)    -> found; caller runs the readiness checks.
    """
    if not NOTEBOOK_INDEX_PATH.is_file():
        return ("error", None)
    try:
        data = json.loads(NOTEBOOK_INDEX_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return ("error", None)
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        entries = data.get("notebooks", data.get("entries", []))
        if not isinstance(entries, list):
            entries = [v for v in data.values() if isinstance(v, dict) and v.get("notebook_id")]
    else:
        return ("error", None)
    for entry in entries:
        if isinstance(entry, dict) and entry.get("notebook_id") == notebook_id:
            return ("ok", entry)
    return ("ok", None)


def check_persona(entry: dict) -> str | None:
    """Return error message if persona_set is not True, else None."""
    if os.environ.get("HARNESS_QA_PERSONA_OVERRIDE") == "1":
        return None
    if entry.get("persona_set") is True:
        return None
    nb_id = entry.get("notebook_id", "unknown")
    title = entry.get("title", "")
    return (
        f"BLOCKED: Persona not configured for notebook {nb_id}"
        f'{f" ({title})" if title else ""}.\n\n'
        "The research-agent quality gate requires NotebookLM persona to be configured "
        "before any Q&A rounds. Run:\n"
        f'  notebooklm configure --persona "..." --notebook {nb_id}\n\n'
        "Then retry the ask command. The persona observer hook will auto-record the configuration.\n"
        "To bypass: HARNESS_QA_PERSONA_OVERRIDE=1"
    )


def check_audit(entry: dict) -> str | None:
    """Return error message if source_audit.completed is not True
    or if hard_rejects_found != hard_rejects_deleted."""
    if os.environ.get("HARNESS_QA_AUDIT_OVERRIDE") == "1":
        return None
    audit = entry.get("source_audit")
    nb_id = entry.get("notebook_id", "unknown")
    title = entry.get("title", "")
    label = f'{nb_id}{f" ({title})" if title else ""}'
    if not isinstance(audit, dict) or audit.get("completed") is not True:
        return (
            f"BLOCKED: Source tier audit not completed for notebook {label}.\n\n"
            "The research-agent quality gate requires a source tier classification audit "
            "before any Q&A rounds. Run:\n"
            f"  python3 ~/projects/research-agent/control-plane/scripts/source-audit.py --notebook {nb_id}\n\n"
            "This will classify all sources, delete hard-rejects, and record the audit trail.\n"
            "To bypass: HARNESS_QA_AUDIT_OVERRIDE=1"
        )
    found = audit.get("hard_rejects_found", 0)
    deleted = audit.get("hard_rejects_deleted", 0)
    if found > 0 and found != deleted:
        remaining = found - deleted
        return (
            f"BLOCKED: {remaining} hard-reject source(s) remain in notebook {label}.\n\n"
            f"The audit found {found} hard-reject sources but only {deleted} were deleted. "
            "Re-run the source audit to delete remaining rejects:\n"
            f"  python3 ~/projects/research-agent/control-plane/scripts/source-audit.py --notebook {nb_id}\n\n"
            "To bypass: HARNESS_QA_AUDIT_OVERRIDE=1"
        )
    return None


def check_scope(entry: dict) -> str | None:
    """Return error message if Phase-0 scope is not recorded, else None.

    Phase 0 requires a written central research question and an output mode
    before any Q&A. Recorded as `central_question` + `output_mode` on the
    notebook's index entry (auto-seeded empty at create time)."""
    if os.environ.get("HARNESS_QA_SCOPE_OVERRIDE") == "1":
        return None
    cq = (entry.get("central_question") or "").strip()
    om = (entry.get("output_mode") or "").strip()
    if cq and om:
        return None
    nb_id = entry.get("notebook_id", "unknown")
    missing = []
    if not cq:
        missing.append("central_question")
    if not om:
        missing.append("output_mode")
    return (
        f"BLOCKED: Phase-0 scope not recorded for notebook {nb_id} "
        f"(missing: {', '.join(missing)}).\n\n"
        "The research-agent quality gate requires the Phase-0 scope — a one-sentence "
        "central research question and an output mode — recorded BEFORE any Q&A. Add both "
        "fields to this notebook's entry in notebook-index.json:\n"
        '  "central_question": "<one-sentence question>",\n'
        '  "output_mode": "Synthesis" | "Implementation Spec" | "Decision Brief" | "Technical Reference" | "Evaluation Report"\n\n'
        "To bypass: HARNESS_QA_SCOPE_OVERRIDE=1"
    )


MIN_TIER_1_3 = 15  # documented pre-Q&A corpus floor (SOURCE-QUALITY.md)


def check_corpus_minimum(entry: dict) -> str | None:
    """Return error message if the audited Tier 1-3 corpus is below the minimum.

    Reads `source_audit.effective_tier_1_3`, produced by source-audit.py v1.1+
    (positive tier allowlist). Legacy audits (pre-v1.1) did not classify Tiers
    1-3 -- their effective_tier_1_3 is a structural 0, not a real signal -- so
    this check fails OPEN for them, detected by the absence of the v1.1
    `unclassified_count` field. Only audits that actually classified tiers are
    enforced, which avoids retroactively blocking notebooks audited before the
    allowlist existed."""
    if os.environ.get("HARNESS_QA_CORPUS_OVERRIDE") == "1":
        return None
    audit = entry.get("source_audit")
    if not isinstance(audit, dict):
        return None  # missing audit is handled by check_audit
    if "unclassified_count" not in audit:
        return None  # legacy audit -- tiers never classified, do not retro-block
    eff = audit.get("effective_tier_1_3", 0)
    try:
        eff = int(eff)
    except (TypeError, ValueError):
        return None
    if eff >= MIN_TIER_1_3:
        return None
    nb_id = entry.get("notebook_id", "unknown")
    title = entry.get("title", "")
    label = f'{nb_id}{f" ({title})" if title else ""}'
    return (
        f"BLOCKED: corpus below the Tier 1-3 minimum for notebook {label}.\n\n"
        f"The audit recognized {eff} Tier 1-3 source(s); the research-agent gate "
        f"requires at least {MIN_TIER_1_3} before any Q&A. Add more high-quality "
        "sources (peer-reviewed journals, preprints, government/standards, .edu) "
        "and re-run the source audit:\n"
        f"  python3 ~/projects/research-agent/control-plane/scripts/source-audit.py --notebook {nb_id}\n\n"
        "Note: sources on domains the allowlist does not recognize are recorded as "
        "'unclassified' and do NOT count toward the minimum. Check the audit output "
        "for unclassified domains -- if any are legitimate, add them to DOMAIN_TIER_MAP.\n"
        "To bypass: HARNESS_QA_CORPUS_OVERRIDE=1"
    )


CAMPAIGN_THRESHOLD = 4
SESSION_STATE_DIR = Path(tempfile.gettempdir())


def check_campaign_boundary(session_id: str, notebook_id: str) -> str | None:
    """Track notebooks used in this session. Return warning if 4+ distinct notebooks."""
    if not session_id:
        return None
    state_path = SESSION_STATE_DIR / f"research-qa-session-{session_id}.json"
    try:
        if state_path.is_file():
            state = json.loads(state_path.read_text())
        else:
            state = {"notebooks": [], "started": datetime.now(timezone.utc).isoformat()}
        notebooks = state.get("notebooks", [])
        if notebook_id not in notebooks:
            notebooks.append(notebook_id)
            state["notebooks"] = notebooks
            state_path.write_text(json.dumps(state, indent=2) + "\n")
        if len(notebooks) >= CAMPAIGN_THRESHOLD:
            return (
                f"CAMPAIGN DRIFT WARNING: This session has used Q&A on {len(notebooks)} "
                f"distinct notebooks (threshold: {CAMPAIGN_THRESHOLD}). "
                "Multi-notebook campaigns are the highest-risk pattern for skipping "
                "quality gates. Consider whether mid-campaign re-verification is needed."
            )
    except (json.JSONDecodeError, OSError):
        pass
    return None


def deny(reason: str) -> None:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(out))
    sys.exit(0)


def _is_evidence_ask(call: object) -> bool:
    """An `evidence.py ask` that will reach the server: the bare ask verb (`ask show` / `ask coverage` are their own
    verbs) and no `--help` / `-h`, since a help request prints and exits before any ask runs (plan 0005 B6)."""
    return call.tool == "evidence.py" and call.verb == "ask" and not (call.has("--help") or call.has("-h"))


def detected_asks(command: str) -> list[str | None]:
    """Every ask in the command, as its notebook (None when the notebook is not certain), through the
    research-agent token detector (plan 0002 Phase E, control-plane/scripts/nblm_detect.py): every spelling
    of `notebooklm ask` (timeout, bash -c, $(...), an absolute path, python -m, ...) and the evidence flow's
    `evidence.py ask --notebook ID`, which runs the CLI itself where no hook sees it. The pre-Phase-E regex is
    the fallback when the detector cannot be imported; a detector failure on text that names the CLI raises
    (the caller denies), never reads as "no ask"."""
    flat = re.sub(r"[\"'\\\n]", "", command).lower()
    if "ask" not in flat:                    # every ask spelling holds a literal `ask` once quotes are gone
        return []
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    try:
        scripts = str(home / "projects" / "research-agent" / "control-plane" / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import nblm_detect as nd
    except Exception:  # noqa: BLE001 -- the detector is optional here; the regex is the old behaviour
        return [extract_notebook_id(command)] if NOTEBOOKLM_ASK_RE.search(command) else []
    scan = nd.scan(command)
    if any("longer than" in o for o in scan.opaque) and "notebooklm" in flat:
        raise ValueError("the command is longer than the research-agent detector reads")
    asks: list[str | None] = []
    for call in scan.evidence:
        if _is_evidence_ask(call):
            asks.append(call.option("--notebook") or None)
    for call in scan.nblm:
        if call.is_ask:
            cands, certain = nd.notebook_candidates(call, os.environ, home)
            asks.append(next(iter(cands)) if certain and len(cands) == 1 else None)
    return asks


def readiness_problem(notebook_id: str | None) -> str | None:
    """The deny text for one ask's notebook, or None (ready, or the index is unreadable: fail open)."""
    if not notebook_id:
        return ("BLOCKED: Cannot determine notebook ID for notebooklm ask command.\n\n"
                "Use explicit --notebook <ID> flag:\n"
                '  notebooklm ask "question" --notebook <ID>\n\n'
                "To bypass: HARNESS_QA_GATE_OVERRIDE=1")
    status, entry = load_notebook_entry(notebook_id)
    if status == "error":
        # Index missing or unreadable -> infrastructure failure. Fail OPEN so a
        # broken/absent index never hard-blocks legitimate work.
        return None
    if entry is None:
        # Index is readable but this notebook was never registered. That means the
        # pre-Q&A discipline (persona, audit, scope) was demonstrably never recorded.
        # Fail CLOSED -- this is the exact hole that let R3 ask before registering.
        return (
            f"BLOCKED: notebook {notebook_id} is not registered in notebook-index.json.\n\n"
            "A notebook has no readiness record until it is registered, so asking now would "
            "run Q&A on an unverified corpus. `notebooklm create` auto-registers a stub entry "
            "via the readiness observer; if this notebook predates that or was created another "
            "way, add an entry with at least:\n"
            f'  {{"notebook_id": "{notebook_id}", "persona_set": false, "source_audit": {{"completed": false}}, "central_question": "", "output_mode": ""}}\n\n'
            "Then configure the persona, run the source audit, and record Phase-0 scope before asking.\n"
            "To bypass: HARNESS_QA_GATE_OVERRIDE=1"
        )
    errors = [e for e in (check_scope(entry), check_persona(entry), check_audit(entry), check_corpus_minimum(entry)) if e]
    return "\n\n---\n\n".join(errors) if errors else None


def main() -> None:
    try:
        raw = sys.stdin.read()
    except OSError:
        sys.exit(0)
    if not raw.strip():
        sys.exit(0)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    if os.environ.get("HARNESS_QA_GATE_OVERRIDE") == "1":
        sys.exit(0)

    tool_name = data.get("tool_name", "")
    if tool_name != "Bash":
        sys.exit(0)

    tool_input = data.get("tool_input", {}) or {}
    command = tool_input.get("command", "") or ""

    try:
        asks = detected_asks(command)
    except Exception as exc:  # noqa: BLE001 -- the detector failed: deny loudly where the text names the CLI
        if "notebooklm" in re.sub(r"[\"'\\]", "", command).lower():
            deny(f"BLOCKED: research-qa-gate could not read this command ({type(exc).__name__}: {exc}). "
                 "Simplify it (one plain `notebooklm ask ... --notebook <ID>`) and retry.\n"
                 "To bypass: HARNESS_QA_GATE_OVERRIDE=1")
        sys.exit(0)
    if not asks:
        sys.exit(0)
    for notebook_id in asks:                 # every ask's notebook, not only the first
        why = readiness_problem(notebook_id)
        if why:
            deny(why)

    session_id = data.get("session_id") or os.environ.get("CLAUDE_SESSION_ID", "")
    campaign_warning = None
    for notebook_id in dict.fromkeys(asks):
        campaign_warning = check_campaign_boundary(session_id, str(notebook_id)) or campaign_warning
    if campaign_warning:
        out = {"additionalContext": campaign_warning}
        print(json.dumps(out))
        sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
