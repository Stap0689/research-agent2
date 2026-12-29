#!/usr/bin/env python3
"""evidence_io.py -- leaf module for the research-agent2 evidence CLI (plan 0002): paths, exit codes,
control-flow signals, hashing, canonical JSON, atomic writes, the advisory file lock and the
argparse/exit-code plumbing every entry point shares.

No module in the evidence family imports anything above this one. The hooks (Phase E) import it too,
so it stays standard-library only and Python 3.9 compatible.

Exit codes (uniform across the plan; never 2, which argparse uses):
  0 ok      1 usage      3 precondition refused (fails closed; also any internal error)
  4 hits / ambiguous / partial / cannot grade absent / verification failed      5 absent-gradable or no span

Lock order, when a command needs both: the notebook dump lock (`.<notebook>.dump.lock` beside the
notebook dir) first, then the registry lock (`.evidence-registry.lock` inside it).
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence, Tuple, Type

EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_HITS, EXIT_ABSENT = 0, 1, 3, 4, 5

PROJECT_ENV = "RESEARCH_AGENT_HOME"
EVIDENCE_ENV = "RA_EVIDENCE_DIR"
REGISTRY_NAME = "evidence-registry.json"   # observability/evidence/<notebook>/<this>; store and hooks share it
LOCK_TIMEOUT = 10.0         # seconds to wait for another writer before refusing
LOCK_POLL = 0.05
_LOCK_BUSY = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)
SID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{7,127}")   # a NotebookLM source id; also a safe filename
# C0/C1 controls plus the BIDI and directional-isolate marks that can reorder what a terminal shows.
_CONTROL_RE = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f" + chr(0x061C) + chr(0x200E) + chr(0x200F)
                         + chr(0x202A) + "-" + chr(0x202E) + chr(0x2066) + "-" + chr(0x2069)
                         + chr(0xD800) + "-" + chr(0xDFFF) + "]")     # lone surrogates too (plan 0006 J, A-11)


class Refused(Exception):
    """A precondition failed; the command exits 3 and prints why."""


class DeadEnd(Refused):
    """A refusal the procedure cannot clear (plan 0004 R1): a valid corrected state exists and no verb reaches it.
    It carries the step that was blocked, the correction the tool can apply ({verb, ...args, effect}, or None) and the
    phase the blocked state belongs to. The CLI and the SubagentStop recorder turn it into a STEER escalation
    (`evidence_gate.steer`), so the user steers in one prompt and the run continues. `evidence_gate.transition` sets
    `root` on the way out, so the handler knows which registry to raise it on. Integrity refusals never use it."""

    def __init__(self, message: str, blocked: str, correction: Optional[dict] = None, phase: Optional[str] = None):
        super().__init__(message)
        self.blocked = blocked
        self.correction = correction
        self.phase = phase
        self.root: Optional[Path] = None


class ProjectionFailed(Refused):
    """A registry transition whose save is COMMITTED; only the gate projection or the head anchor after it failed
    (`evidence_gate.transaction`). Still a Refused for the exit code (3) and the hooks, so a handler that must not take
    a committed write for a refusal catches this first (pyreview Phase B: `run_ask` recorded a failed attempt for an
    ask it had registered)."""


class Usage(Exception):
    """Bad arguments; the command exits 1."""


def project_root() -> Path:
    """The research-agent project (RESEARCH_AGENT_HOME or ~/projects/research-agent). Read at call
    time, never at import, so tests and callers can redirect it with the environment."""
    return Path(os.environ.get(PROJECT_ENV, str(Path.home() / "projects" / "research-agent")))


def evidence_dir() -> Path:
    """observability/evidence/ (or RA_EVIDENCE_DIR). Read at call time for the same reason."""
    return Path(os.environ.get(EVIDENCE_ENV, str(project_root() / "observability" / "evidence")))


def now() -> str:
    """UTC timestamp in ISO 8601."""
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(encode(text))


def encode(text: str) -> bytes:
    """UTF-8 with surrogatepass: a lone surrogate in NotebookLM's extraction must round-trip to
    disk byte for byte rather than crash the dump."""
    return text.encode("utf-8", "surrogatepass")


def decode(data: bytes) -> str:
    return data.decode("utf-8", "surrogatepass")


def collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def printable(text: str) -> str:
    """Third-party text for a terminal line: C0/C1 control characters (ANSI escapes, backspaces) and
    BIDI marks become U+FFFD so a crafted source title or passage cannot rewrite what the reader sees.
    JSON output goes through `emit_json`, which escapes everything non-ASCII instead."""
    return _CONTROL_RE.sub(chr(0xFFFD), text)


DELIM_OPEN, DELIM_CLOSE = "<<<", ">>>"


def delimited(text: object, cap: Optional[int] = None) -> str:
    """Third-party text (an actor's claim text, a witness's note, a thread label) as delimited data on one
    line for a brief or a card: controls and BIDI marks replaced (`printable`), the closing delimiter defused
    so the text cannot end its own quotation, whitespace collapsed. Shown whole unless `cap` is given (plan 0006 J,
    G6 A-4: a witness card that cut an item's text PASSed what it had not read; every judged text is shown whole)."""
    s = " ".join(str(text if text is not None else "").split())
    s = printable(s).replace(DELIM_CLOSE, "> > >")
    if cap is not None and len(s) > cap:
        s = s[:cap] + f" [+{len(s) - cap} chars]"
    return f"{DELIM_OPEN}{s}{DELIM_CLOSE}"


def canonical_json(obj: object) -> str:
    """Sorted keys, compact separators, non-ASCII kept: the one serialization every content hash
    is computed over (plan 0002 section 3, Hash)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_hash(obj: object) -> str:
    return sha256_text(canonical_json(obj))


def fsync_dir(path: Path) -> None:
    """Flush a directory so a completed rename survives power loss (plain fsync; a flush request on
    macOS, which is enough for this record)."""
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write to a temp file in the target directory, fsync, rename over the target, fsync the dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def atomic_write_json(path: Path, data: object, indent: Optional[int] = 2) -> None:
    atomic_write_bytes(path, encode(json.dumps(data, indent=indent, ensure_ascii=False) + "\n"))


def guard_out_path(raw: object, forbidden: Sequence[Tuple[Path, str]]) -> Path:
    """An output path a verb may write: expanded and resolved, outside every (dir, what-it-is) in `forbidden`, and not
    an existing non-regular file. Shared by `render --out` and `claim draft --out` (pyreview Phase C, CWE-22: an unguarded
    `--out <registry path> --force` replaced a registry copy with a draft)."""
    out = Path(str(raw)).expanduser().resolve()
    for root, what in forbidden:
        r = Path(root).expanduser().resolve()
        if out == r or r in out.parents:
            raise Usage(f"--out must not point inside the {what} {r}")
    if out.exists() and not out.is_file():
        raise Usage(f"--out {out} exists and is not a regular file")
    return out


def read_json(path: Path, what: str = "file") -> object:
    """Parse a JSON file; any failure is a refusal that names the file."""
    try:
        return json.loads(decode(Path(path).read_bytes()))
    except (OSError, ValueError) as exc:
        raise Refused(f"unreadable {what} {path}: {exc}") from exc


def read_text(path: Path, what: str = "file") -> str:
    """Read a UTF-8 text file; an unreadable or undecodable file is a named refusal, never a traceback."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"cannot read {what} {path}: {exc}") from exc


def emit_json(obj: object) -> None:
    """JSON for a terminal or a pipe: every non-ASCII codepoint escaped, so no C1 control or BIDI mark
    in third-party text reaches the terminal raw (ensure_ascii=False lets U+009B through)."""
    print(json.dumps(obj, indent=2, ensure_ascii=True))


@contextmanager
def locked(lock_path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """Exclusive advisory lock (fcntl.flock) on lock_path for the duration of the block. Two writers
    on one registry or one corpus dir serialize; a writer that cannot get the lock within timeout
    is refused rather than left to clobber. Any flock error other than contention is raised as is."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in _LOCK_BUSY:
                    raise
                if time.monotonic() >= deadline:
                    raise Refused(f"{lock_path} is held by another process (waited {timeout:.0f}s)") from exc
                time.sleep(LOCK_POLL)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def configure_stdout() -> None:
    """A lone surrogate in a hit must not crash output."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")


class UsageParser(argparse.ArgumentParser):
    """argparse exits 2 on a bad command line; the plan reserves 2, so usage errors exit 1. Abbreviated long
    options are refused (`--corp` for `--corpus`, `--noteb` for `--notebook`): the Phase E gate matches option
    names exactly, so an abbreviation would slip past it (pyreview Phase E). Subparsers inherit the class."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        sys.exit(EXIT_USAGE)


Handler = Tuple[Type[BaseException], Callable[[BaseException], int]]


def run_main(func: Callable[[argparse.Namespace], int], args: argparse.Namespace,
             handlers: Sequence[Handler] = ()) -> int:
    """The one exception-to-exit-code ladder. Usage -> 1; a Refused whose class has a registered handler (DeadEnd,
    plan 0004) -> that handler; any other Refused -> 3; each extra handler in order for the rest; and any other
    exception exits 3 (fail closed) with the traceback on stderr, so an internal error is never mistaken for a usage
    error or a verdict."""
    try:
        return func(args)
    except Usage as exc:
        print(f"USAGE: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Refused as exc:
        for klass, handler in handlers:            # a registered Refused subclass (DeadEnd) owns its own exit
            if issubclass(klass, Refused) and isinstance(exc, klass):
                return handler(exc)
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 -- fail closed unless a registered handler owns this class
        for klass, handler in handlers:
            if isinstance(exc, klass):
                return handler(exc)
        traceback.print_exc()
        print("REFUSED: internal error (see traceback above)", file=sys.stderr)
        return EXIT_REFUSED
