#!/usr/bin/env python3
"""Batch retroactive source audit for all un-audited notebooks.

Usage:
  retroactive-audit.py [--dry-run] [--force] [--notebook <ID>] [--check-markdown]

Without --notebook: audits all entries in notebook-index.json that lack
source_audit.completed = true.
With --notebook: audits a single notebook regardless of current state.
With --force: re-audits even if already completed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

NOTEBOOK_INDEX_PATH = Path.home() / "projects" / "research-agent" / "observability" / "notebook-index.json"
AUDIT_SCRIPT = Path(__file__).parent / "source-audit.py"


def load_entries() -> list[dict]:
    if not NOTEBOOK_INDEX_PATH.is_file():
        print(f"ERROR: notebook-index.json not found at {NOTEBOOK_INDEX_PATH}", file=sys.stderr)
        return []
    try:
        data = json.loads(NOTEBOOK_INDEX_PATH.read_text())
    except (json.JSONDecodeError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        entries = data.get("notebooks", data.get("entries", []))
        if isinstance(entries, list):
            return entries
    return []


def needs_audit(entry: dict, force: bool) -> bool:
    if force:
        return True
    audit = entry.get("source_audit")
    if not isinstance(audit, dict):
        return True
    return audit.get("completed") is not True


def run_single_audit(notebook_id: str, dry_run: bool, check_markdown: bool) -> bool:
    cmd = [sys.executable, str(AUDIT_SCRIPT), "--notebook", notebook_id]
    if dry_run:
        cmd.append("--dry-run")
    if check_markdown:
        cmd.append("--check-markdown")
    try:
        result = subprocess.run(cmd, timeout=300)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        print(f"  TIMEOUT: audit of {notebook_id} exceeded 5 minutes", file=sys.stderr)
        return False
    except OSError as e:
        print(f"  ERROR: {e}", file=sys.stderr)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch retroactive source audit")
    parser.add_argument("--notebook", help="Audit a single notebook by ID")
    parser.add_argument("--dry-run", action="store_true", help="Classify only, no deletions or index updates")
    parser.add_argument("--force", action="store_true", help="Re-audit even if already completed")
    parser.add_argument("--check-markdown", action="store_true", help="Check MARKDOWN provenance via fulltext")
    args = parser.parse_args()

    if not AUDIT_SCRIPT.is_file():
        print(f"ERROR: source-audit.py not found at {AUDIT_SCRIPT}", file=sys.stderr)
        sys.exit(1)

    if args.notebook:
        print(f"Auditing single notebook: {args.notebook}")
        ok = run_single_audit(args.notebook, args.dry_run, args.check_markdown)
        sys.exit(0 if ok else 1)

    entries = load_entries()
    if not entries:
        print("No entries found in notebook-index.json.")
        sys.exit(0)

    to_audit = [e for e in entries if isinstance(e, dict) and e.get("notebook_id") and needs_audit(e, args.force)]

    if not to_audit:
        print("All notebooks already audited. Use --force to re-audit.")
        sys.exit(0)

    print(f"Found {len(to_audit)} notebook(s) needing audit (of {len(entries)} total).\n")

    success = 0
    failed = 0
    for i, entry in enumerate(to_audit):
        nb_id = entry["notebook_id"]
        title = entry.get("title", "")
        print(f"[{i+1}/{len(to_audit)}] {nb_id} - {title}")
        if run_single_audit(nb_id, args.dry_run, args.check_markdown):
            success += 1
        else:
            failed += 1
        print()

    print(f"\nBatch audit complete: {success} succeeded, {failed} failed (of {len(to_audit)} total).")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
