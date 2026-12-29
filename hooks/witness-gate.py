#!/usr/bin/env python3
"""PreToolUse gate for research-agent2 (Bash, Write, Edit, MultiEdit, NotebookEdit).

A shim: every rule lives in the engine's `gate_policy.decide`. This file reads the payload, prints a deny or
exits silently, and records the schema-1 cadence bumps an allowed ask earns (`witness_state.bump_asks`).

When the engine can't be loaded or a rule errors, a call that touches the evidence flow is denied and says why.
Everything else passes, so a broken install never blocks unrelated work.
"""

import json
import os
import pwd
import re
import sys
from pathlib import Path

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
SCRIPTS = HOME / "projects" / "research-agent" / "control-plane" / "scripts"
FLOW_MARKS = ("notebooklm", "evidence.py", "witness.py", "ra2-anchor", "witness-state", "observability/evidence")


def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def touches_flow(payload: dict) -> bool:
    """Whether the call names the evidence flow at all; read only when the policy itself failed."""
    ti = payload.get("tool_input")
    ti = ti if isinstance(ti, dict) else {}
    text = " ".join(str(ti.get(k) or "") for k in ("command", "file_path", "notebook_path"))
    text = re.sub(r"[\"'\\\n]", "", text).lower()
    return any(m in text for m in FLOW_MARKS)


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    try:
        sys.path.insert(0, str(SCRIPTS))
        import gate_policy as gp
        import witness_state as ws
        decision = gp.decide(payload, gp.World.for_hook(os.environ, HOME))
        if decision.deny:
            deny(decision.deny)
            return
        for notebook, n in decision.bumps.items():
            ws.bump_asks(notebook, n)
    except Exception as exc:  # noqa: BLE001 -- fail closed on the flow, open on everything else
        if touches_flow(payload):
            deny(f"BLOCKED: witness-gate errored ({type(exc).__name__}: {exc}). Nothing was run. Check the engine "
                 f"under {SCRIPTS} and retry.")


if __name__ == "__main__":
    main()
    sys.exit(0)
