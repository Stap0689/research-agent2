#!/usr/bin/env python3
"""PostToolUse reminder for research-agent2 (Bash).

A shim over the engine's `gate_policy.reinject`: after a call that touches the evidence flow, it puts the
notebook's current gate back in context, so the session works from recorded state and not from memory. It never
blocks. An error goes to stderr and the call stands. WITNESS_REINJECT_OVERRIDE=1 turns it off.
"""

import json
import os
import pwd
import sys
from pathlib import Path

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
SCRIPTS = HOME / "projects" / "research-agent" / "control-plane" / "scripts"


def main() -> None:
    if os.environ.get("WITNESS_REINJECT_OVERRIDE") == "1":
        return
    payload = json.loads(sys.stdin.read() or "{}")
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return
    tool_input = payload.get("tool_input")
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    if not command:
        return
    sys.path.insert(0, str(SCRIPTS))
    import gate_policy as gp
    world = gp.World.for_hook(os.environ, HOME)
    message = gp.reinject(command, world, world.core_lines)
    if message:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 -- a reminder never disturbs the call it follows
        print(f"witness-reinject: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(0)
