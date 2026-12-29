#!/usr/bin/env python3
"""PostToolUse observer: auto-record persona configuration in notebook-index.json.

Detects successful 'notebooklm configure --persona' commands via Bash tool
and sets persona_set=true + persona_set_at timestamp in notebook-index.json.

Fail-open on exceptions (exit 0).
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PERSONA_CMD_RE = re.compile(r"\bnotebooklm\s+configure\b.*--persona\b")
CREATE_CMD_RE = re.compile(r"\bnotebooklm\s+create\b")
NOTEBOOK_FLAG_RE = re.compile(r"(?:--notebook|-n)\s+([0-9a-f-]{8,})")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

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


CREATE_TITLE_RE = re.compile(r"""notebooklm\s+create\s+(["'])(.+?)\1""")


def extract_create_title(command: str) -> str:
    m = CREATE_TITLE_RE.search(command)
    return m.group(2) if m else ""


def register_notebook(notebook_id: str, title: str = "") -> None:
    """Append a stub entry for a newly created notebook so the readiness gate has
    something to enforce against. Creates the index file if missing. No-op if the
    notebook is already registered. Seeds persona/audit/scope as unmet."""
    try:
        if NOTEBOOK_INDEX_PATH.is_file():
            raw = json.loads(NOTEBOOK_INDEX_PATH.read_text())
        else:
            raw = {"notebooks": []}
    except (json.JSONDecodeError, OSError):
        return

    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = raw.get("notebooks")
        if not isinstance(entries, list):
            entries = raw.get("entries")
        if not isinstance(entries, list):
            entries = []
            raw["notebooks"] = entries
    else:
        return

    for entry in entries:
        if isinstance(entry, dict) and entry.get("notebook_id") == notebook_id:
            return  # already registered -- do not clobber

    entries.append({
        "notebook_id": notebook_id,
        "title": title,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "persona_set": False,
        "source_audit": {"completed": False},
        "central_question": "",
        "output_mode": "",
    })
    try:
        NOTEBOOK_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
        NOTEBOOK_INDEX_PATH.write_text(json.dumps(raw, indent=2) + "\n")
    except OSError:
        pass


def record_persona(notebook_id: str) -> None:
    if not NOTEBOOK_INDEX_PATH.is_file():
        return
    try:
        raw = json.loads(NOTEBOOK_INDEX_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return

    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = raw.get("notebooks", raw.get("entries", []))
        if not isinstance(entries, list):
            return
    else:
        return

    updated = False
    for entry in entries:
        if isinstance(entry, dict) and entry.get("notebook_id") == notebook_id:
            entry["persona_set"] = True
            entry["persona_set_at"] = datetime.now(timezone.utc).isoformat()
            updated = True
            break

    if updated:
        try:
            NOTEBOOK_INDEX_PATH.write_text(json.dumps(raw, indent=2) + "\n")
        except OSError:
            pass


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

    tool_name = data.get("tool_name", "")
    if tool_name != "Bash":
        sys.exit(0)

    tool_input = data.get("tool_input", {}) or {}
    command = tool_input.get("command", "") or ""

    is_persona = bool(PERSONA_CMD_RE.search(command))
    is_create = bool(CREATE_CMD_RE.search(command)) and not is_persona
    if not (is_persona or is_create):
        sys.exit(0)

    tool_response = data.get("tool_response", {}) or {}
    stdout = tool_response.get("stdout", "") or ""
    stderr = tool_response.get("stderr", "") or ""
    if "error" in stderr.lower() or "failed" in stderr.lower():
        sys.exit(0)

    if is_create:
        # New notebook: register a stub entry so the readiness gate has state to
        # enforce against. The new ID appears in create's output, not a flag.
        m = UUID_RE.search(stdout)
        if m:
            register_notebook(m.group(0), extract_create_title(command))
        sys.exit(0)

    # Persona configuration on an already-registered notebook.
    notebook_id = extract_notebook_id(command)
    if not notebook_id:
        sys.exit(0)
    record_persona(notebook_id)
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
