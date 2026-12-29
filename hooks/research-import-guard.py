#!/usr/bin/env python3
"""PostToolUse guard: detect the `research wait --import-all` duplication bug.

`notebooklm research wait --import-all` re-imports the full result set on every
timeout retry. A single query returning 71 sources can balloon to 378 (5x) if the
wait times out and retries several times. This hook fires immediately after a
successful import-all, fetches the current source list, and flags duplicate
clusters (same URL, or same title when URL is absent) BEFORE the source audit or
any Q&A runs on a polluted corpus.

It is detection-only: it never deletes sources (deletions are destructive and
require explicit confirmation). It surfaces the dedup question and the delete
commands so the operator can clean up deliberately.

Fail-open on everything (exit 0): a broken guard must never block research work.

Env overrides:
  IMPORT_GUARD_OVERRIDE=1  -- skip this guard for one call
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

# `research wait` as a command invocation, plus the --import-all flag.
RESEARCH_WAIT_RE = re.compile(r"(?:^|[;&|]\s*|\$\(\s*)notebooklm\s+research\s+wait\b")
IMPORT_ALL_RE = re.compile(r"--import-all\b")
NOTEBOOK_FLAG_RE = re.compile(r"(?:--notebook|-n)\s+([0-9a-f-]{8,})")

CONTEXT_CANDIDATES = [
    os.path.expanduser("~/.notebooklm/context.json"),
    os.path.expanduser("~/.config/notebooklm/context.json"),
]

# Only warn once redundancy is real, not on incidental single collisions.
DUP_CLUSTER_THRESHOLD = 1  # >=1 cluster with >1 member triggers the warning


def extract_notebook_id(command: str) -> str | None:
    m = NOTEBOOK_FLAG_RE.search(command)
    if m:
        return m.group(1)
    for path in CONTEXT_CANDIDATES:
        try:
            with open(path) as fh:
                ctx = json.load(fh)
            nb = ctx.get("notebook_id") or ctx.get("active_notebook")
            if nb:
                return nb
        except (OSError, json.JSONDecodeError):
            continue
    return None


def fetch_sources(notebook_id: str) -> list[dict]:
    try:
        result = subprocess.run(
            ["notebooklm", "source", "list", "--json", "--notebook", notebook_id],
            capture_output=True, text=True, timeout=45,
        )
        if result.returncode != 0:
            return []
        data = json.loads(result.stdout)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("sources", data.get("items", []))
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return []
    return []


def find_duplicates(sources: list[dict]) -> tuple[int, int, list[str]]:
    """Group sources by normalized URL (fallback title). Return
    (cluster_count, extra_source_count, sample_titles)."""
    groups: dict[str, list[dict]] = {}
    for s in sources:
        url = s.get("url") or s.get("web_url") or ""
        title = s.get("title", "")
        key = (url or title).strip().lower()
        if key:
            groups.setdefault(key, []).append(s)
    clusters = {k: v for k, v in groups.items() if len(v) > 1}
    extra = sum(len(v) - 1 for v in clusters.values())
    samples = []
    for v in list(clusters.values())[:5]:
        t = (v[0].get("title") or v[0].get("url") or "?")[:70]
        samples.append(f"{t}  (x{len(v)})")
    return len(clusters), extra, samples


def emit_context(msg: str) -> None:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": msg,
        }
    }
    print(json.dumps(out))
    sys.exit(0)


def main() -> None:
    if os.environ.get("IMPORT_GUARD_OVERRIDE") == "1":
        sys.exit(0)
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

    if data.get("tool_name") != "Bash":
        sys.exit(0)

    command = (data.get("tool_input", {}) or {}).get("command", "") or ""
    if not (RESEARCH_WAIT_RE.search(command) and IMPORT_ALL_RE.search(command)):
        sys.exit(0)

    # Don't bother inspecting a failed import.
    resp = data.get("tool_response", {}) or {}
    stderr = (resp.get("stderr", "") or "").lower()
    if "error" in stderr or "failed" in stderr:
        sys.exit(0)

    notebook_id = extract_notebook_id(command)
    if not notebook_id:
        sys.exit(0)

    sources = fetch_sources(notebook_id)
    if not sources:
        sys.exit(0)

    clusters, extra, samples = find_duplicates(sources)
    if clusters < DUP_CLUSTER_THRESHOLD:
        sys.exit(0)

    sample_block = "\n".join(f"    - {s}" for s in samples)
    emit_context(
        f"IMPORT DEDUP WARNING for notebook {notebook_id}: "
        f"{clusters} duplicate cluster(s) totalling {extra} redundant source(s) "
        f"detected after `research wait --import-all`. This is the known re-import "
        f"bug (each wait retry re-imports the full set).\n\n"
        f"Sample duplicated sources:\n{sample_block}\n\n"
        f"Deduplicate BEFORE the source audit or any Q&A. Identify duplicates:\n"
        f'  notebooklm ask "List every source grouped by title. For each title '
        f'appearing more than once, list all source IDs as TITLE | COUNT | IDs." '
        f"--save-as-note --notebook {notebook_id}\n"
        f"Then delete all but one copy of each:\n"
        f"  notebooklm source delete <duplicate_id> --yes --notebook {notebook_id}\n\n"
        f"To silence this guard for one call: IMPORT_GUARD_OVERRIDE=1"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
