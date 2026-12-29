#!/usr/bin/env python3
"""nblm.py -- the notebooklm CLI boundary for the research-agent2 evidence tooling (plan 0002).

Everything that shells out to `notebooklm` lives here: resolving the executable, recording what ran,
`source list --json` and `source fulltext --json`. Measured contracts are in
the private design reference, section 4. Python 3.9 compatible.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Tuple

from evidence_io import SID_RE, Refused, sha256_bytes

CLI_ENV = "RA_NOTEBOOKLM_CLI"
FETCH_TIMEOUT = 120
FETCH_PAUSE = 0.3           # between fulltext fetches: NotebookLM is never hammered
RETRY_PAUSE = 2.0           # before the one retry of a failed fetch
STDERR_KEEP = 300
REDACTED = "<redacted>"

# CLI stderr is persisted into the corpus manifest `error` field. Two passes mask anything that
# looks like a credential before it lands there: key-based (a secret-shaped name followed by a
# value, in any of the quoting styles a JSON, Python-repr or env-style message uses) and
# shape-based (Google OAuth/API tokens, JWTs, Secure cookies, and any long opaque run).
_KEY_RE = re.compile(
    r"(?i)(bearer\s+|basic\s+|(?:access_token|refresh_token|id_token|token|cookie|secret|password|passwd|"
    r"api[_-]?key|key|sid|session[_-]?id|psid\w*|sapisidhash)[\"']?\s*[=:]\s*[\"']?)[A-Za-z0-9._~+/=-]{8,}")
_SHAPE_RES = (
    re.compile(r"ya29\.[\w.-]+"),
    re.compile(r"AIza[\w-]{30,}"),
    re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}(?:\.[\w-]+)?"),
    re.compile(r"g\.a000[\w-]+"),
    re.compile(r"__Secure-\w+=[^;\s'\"]+"),
    re.compile(r"[A-Za-z0-9+/=_-]{40,}"),
)


def redact(text: str, keep: int = STDERR_KEEP) -> str:
    """Mask credential-shaped text, then cap the length. Applied to every stderr fragment that is
    stored (nothing persisted bypasses it)."""
    out = _KEY_RE.sub(r"\1" + REDACTED, text.strip())
    for pat in _SHAPE_RES:
        out = pat.sub(REDACTED, out)
    return out[:keep]


def cli_path() -> str:
    """The notebooklm executable: RA_NOTEBOOKLM_CLI, then PATH, then ~/.local/bin."""
    override = os.environ.get(CLI_ENV)
    if override:
        return override
    found = shutil.which("notebooklm")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "notebooklm"
    if fallback.exists():
        return str(fallback)
    raise Refused("notebooklm CLI not found (not on PATH, not at ~/.local/bin/notebooklm)")


def trusted_cli_path() -> str:
    """The CLI the schema-2 ask path runs (`evidence.py ask`, `reconcile-history`): ~/.local/bin/notebooklm under
    the password-database home. No RA_NOTEBOOKLM_CLI override and no PATH lookup: a PATH prefix or an override
    would let one fake CLI answer both the ask and the history that audits it (pyreview Phase E)."""
    if os.environ.get(CLI_ENV):
        raise Refused(f"{CLI_ENV} is set; the evidence flow's ask path runs only the installed CLI (unset it)")
    path = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "bin" / "notebooklm"
    if not path.exists():
        raise Refused(f"the trusted notebooklm CLI is not installed at {path}")
    return str(path)


def cli_record() -> dict:
    """What ran: the resolved path, its sha256 and whether an env override chose it, so a
    substituted CLI is visible in the manifest afterwards."""
    path = cli_path()
    real = os.path.realpath(path)
    try:
        digest = sha256_bytes(Path(real).read_bytes())
    except OSError:
        digest = None
    return {"path": path, "realpath": real, "sha256": digest,
            "override": bool(os.environ.get(CLI_ENV)), "version": cli_version()}


def run_cli(args: List[str], timeout: int = FETCH_TIMEOUT, trusted: bool = False) -> Tuple[int, str, str]:
    """(returncode, stdout, stderr); -1 on timeout or a process that could not start. Callers branch
    on the code, so `check` is deliberately off. `trusted`: run `trusted_cli_path()` (the ask path)."""
    try:
        proc = subprocess.run([trusted_cli_path() if trusted else cli_path(), *args], capture_output=True, text=True, encoding="utf-8",  # noqa: PLW1510
                              errors="surrogatepass", timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except OSError as exc:
        return -1, "", f"cannot run notebooklm: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


def cli_version() -> str:
    rc, out, _ = run_cli(["--version"], timeout=30)
    return out.strip().splitlines()[0] if rc == 0 and out.strip() else "unknown"


def fetch_source_list(notebook: str) -> List[dict]:
    """`source list --json`, validated: a sources array whose count matches and whose ids are
    well-formed (an id becomes a filename and a subprocess argument)."""
    rc, out, err = run_cli(["source", "list", "--json", "--notebook", notebook])
    if rc != 0:
        raise Refused(f"source list failed (exit {rc}): {redact(err)}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise Refused(f"source list returned non-JSON: {exc}") from exc
    sources = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(sources, list):
        raise Refused("source list JSON has no 'sources' array")
    if isinstance(data.get("count"), int) and data["count"] != len(sources):
        raise Refused(f"source list says count={data['count']} but returned {len(sources)} sources")
    if not sources:
        raise Refused("the notebook has no sources; nothing to dump")
    seen = set()
    for i, src in enumerate(sources, 1):
        sid = src.get("id") if isinstance(src, dict) else None
        if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
            raise Refused(f"source #{i} has a malformed id {sid!r}")
        if sid in seen:
            raise Refused(f"source id {sid} is listed twice")
        seen.add(sid)
    return sources


def fetch_fulltext(notebook: str, sid: str) -> Tuple[Optional[dict], str]:
    """(payload, error). One retry after RETRY_PAUSE. The payload's `content` is the raw text;
    `char_count` is the CLI's own count and is checked against len(content) by the caller."""
    last = ""
    for attempt in (1, 2):
        rc, out, err = run_cli(["source", "fulltext", sid, "--json", "--notebook", notebook])
        if rc == 0:
            try:
                data = json.loads(out)
            except json.JSONDecodeError as exc:
                last = f"non-JSON fulltext: {exc}"
            else:
                if isinstance(data, dict) and isinstance(data.get("content"), str):
                    return data, ""
                last = "fulltext JSON has no string 'content'"
        else:
            last = f"exit {rc}: {redact(err)}"
        if attempt == 1:
            time.sleep(RETRY_PAUSE)
    return None, last
