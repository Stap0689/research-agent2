#!/usr/bin/env python3
"""PreToolUse gate for research-agent2 findings deliverables (Write, Edit, MultiEdit).

A shim over the engine's `gate_policy.decide_deliverable`: a `.md` file under a `/findings/` directory can't be
written until a CRITIC certificate stands or the user has recorded a decision to end the run.

When the engine can't be loaded, findings writes are denied and every other write passes.
"""

import json
import os
import pwd
import sys
from pathlib import Path

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
SCRIPTS = HOME / "projects" / "research-agent" / "control-plane" / "scripts"


def is_findings_path(path: str) -> bool:
    """The same test as gate_policy.is_findings_path, kept here for when that module can't be imported."""
    p = path.lower()
    return "/findings/" in p and p.endswith(".md")


def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Write", "Edit", "MultiEdit"):
        return
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or not is_findings_path(str(tool_input.get("file_path") or "")):
        return
    try:
        sys.path.insert(0, str(SCRIPTS))
        import gate_policy as gp
        decision = gp.decide_deliverable(tool_input, gp.World.for_hook(os.environ, HOME))
        if decision.deny:
            deny(decision.deny)
    except Exception as exc:  # noqa: BLE001 -- an unchecked deliverable is never let through silently
        deny(f"BLOCKED: completeness-gate errored ({type(exc).__name__}: {exc}). The findings file was not written. "
             f"Check the engine under {SCRIPTS} and retry.")


if __name__ == "__main__":
    main()
    sys.exit(0)
