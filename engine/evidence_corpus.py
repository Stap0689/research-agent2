#!/usr/bin/env python3
"""evidence_corpus.py -- the per-notebook corpus for research-agent2 evidence (plan 0002).

Layout (one per notebook):
  observability/evidence/<notebook>/corpus/<source_id>.txt    raw `source fulltext` content, no
                                                              whitespace collapse, UTF-8
  observability/evidence/<notebook>/corpus-manifest.json      sid, title, role, bytes, sha256, ...
  observability/evidence/<notebook>/corpus-v<N>/              the previous corpus after a --refresh

This module owns the manifest schema, validation (every defect is a refusal: exit 3, never an
empty search), the lazily folded `Corpus`, and `select_span`, the one rule by which a phrase
becomes a located quote. It has no CLI handlers; see evidence_corpus_cli.py.

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import argparse
import json
import re
import stat
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

import evidence_text as et
from evidence_io import SID_RE, Refused, Usage, decode, encode, evidence_dir, now, sha256_bytes

MANIFEST_NAME = "corpus-manifest.json"
CORPUS_SUBDIR = "corpus"
MANIFEST_SCHEMA = 1
ROLES = ("evidence", "subject", "excluded")
MAX_SOURCE_BYTES = 64 * 1024 * 1024
NOTEBOOK_RE = re.compile(r"[0-9a-fA-F-]{8,64}")
GROUP_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}")

# NotebookLM re-signs embedded image URLs between fulltext fetches (measured 2026-10-26 on 9530f519:
# all 34 image-bearing sources differ from the 2026-10-25 dump, 23 of 34 differ between two fetches
# ten minutes apart, always at identical lengths; with the token masked, zero differences remain).
# The raw text is stored as fetched; the stable form masks the token so a refresh with no textual
# change keeps its stable sha.
IMAGE_URL_RE = re.compile(r"(https://lh3\.googleusercontent\.com/notebooklm/)[A-Za-z0-9_=-]+")


def stable_text(text: str) -> str:
    return IMAGE_URL_RE.sub(r"\1<IMG>", text)


def content_sha(sources: List[dict], key: str = "sha256") -> str:
    """Content address of a corpus: the sorted (sid, sha) pairs. Timestamps do not enter it."""
    lines = sorted(f"{s['sid']}:{s.get(key) or ''}" for s in sources)
    return sha256_bytes("\n".join(lines).encode("ascii"))


def notebook_dir(notebook: str) -> Path:
    if not isinstance(notebook, str) or not NOTEBOOK_RE.fullmatch(notebook):
        raise Usage(f"{notebook!r} is not a notebook id")
    return evidence_dir() / notebook


# --------------------------------------------------------------------------- manifest rows


def source_entry(sid: str, src: dict, prior: dict, payload: Optional[dict], err: str) -> dict:
    """One manifest row. The role and group carry over from the previous corpus version."""
    entry = {
        "sid": sid,
        "title": src.get("title"),
        "kind": (payload or {}).get("kind") or src.get("type"),
        "status": src.get("status"),
        "role": prior.get("role", "evidence"),
        "group": prior.get("group"),
        "file": f"{CORPUS_SUBDIR}/{sid}.txt",
        "fetched_at": now(),
    }
    if payload is None:
        entry.update(error=err, bytes=None, chars=None, sha256=None, stable_sha256=None)
        return entry
    content = payload["content"]
    data = encode(content)
    reported = payload.get("char_count")
    entry.update(bytes=len(data), chars=len(content), reported_chars=reported,
                 sha256=sha256_bytes(data), stable_sha256=sha256_bytes(encode(stable_text(content))),
                 image_urls=len(IMAGE_URL_RE.findall(content)))
    if len(data) > MAX_SOURCE_BYTES:
        entry["error"] = f"fulltext is {len(data)} bytes, over the {MAX_SOURCE_BYTES} cap"
    elif entry["role"] != "excluded" and not et.has_alnum(content):
        entry["error"] = "fulltext holds no letters or digits (empty extraction)"
    elif isinstance(reported, int) and reported != len(content):
        # The CLI's own count disagrees with what it returned: a truncated or re-encoded fulltext.
        entry["error"] = f"fulltext char_count {reported} != {len(content)} chars received (truncated fetch?)"
    return entry


def build_manifest(notebook: str, entries: List[dict], previous: Optional[dict], cli: dict) -> dict:
    errors = sum(1 for e in entries if e.get("error"))
    version = int((previous or {}).get("corpus_version", 0)) + 1
    fetched_at = now()
    sha, stable = content_sha(entries), content_sha(entries, "stable_sha256")
    history_row = {"corpus_version": version, "fetched_at": fetched_at, "content_sha": sha,
                   "stable_content_sha": stable, "count": len(entries), "complete": errors == 0}
    return {
        "schema": MANIFEST_SCHEMA,
        "notebook": notebook,
        "corpus_version": version,
        "complete": errors == 0,
        "count": len(entries),
        "content_sha": sha,
        "stable_content_sha": stable,
        "fetched_at": fetched_at,
        "cli": cli,
        "sources": entries,
        "history": [*(previous or {}).get("history", []), history_row],
    }


# --------------------------------------------------------------------------- loading


class LazyDocs(Mapping[str, et.Folded]):
    """sid -> Folded, folding each source on first access. Folding the whole 9530f519 corpus
    costs about 3.5 s; a locate on one source should not pay for the other 86."""

    def __init__(self, raws: Dict[str, str], cache: Dict[str, et.Folded]):
        self._raws = raws
        self._cache = cache

    def __getitem__(self, sid: str) -> et.Folded:
        doc = self._cache.get(sid)
        if doc is None:
            doc = self._cache[sid] = et.Folded(self._raws[sid])
        return doc

    def __iter__(self) -> Iterator[str]:
        return iter(self._raws)

    def __len__(self) -> int:
        return len(self._raws)


class Corpus:
    """A validated corpus: its manifest, every source's raw text, and lazily folded documents."""

    def __init__(self, root: Path, manifest: dict, manifest_sha256: str, raws: Dict[str, str]):
        self.root = root
        self.manifest = manifest
        self.manifest_sha256 = manifest_sha256
        self.raws = raws
        self.by_sid = {s["sid"]: s for s in manifest["sources"]}
        self._folded: Dict[str, et.Folded] = {}
        self.docs = LazyDocs(raws, self._folded)

    @property
    def label(self) -> str:
        m = self.manifest
        return f"notebook {m.get('notebook')} corpus v{m.get('corpus_version')} ({m.get('content_sha', '')[:12]})"

    def provenance(self) -> dict:
        """What every JSON output pins its verdict to."""
        m = self.manifest
        return {"notebook": m.get("notebook"), "version": m.get("corpus_version"), "content_sha": m.get("content_sha"),
                "stable_content_sha": m.get("stable_content_sha"), "manifest_sha256": self.manifest_sha256,
                "root": str(self.root)}

    def raw(self, sid: str) -> str:
        return self.raws[sid]

    def role(self, sid: str) -> str:
        return self.by_sid[sid].get("role", "evidence")

    def group(self, sid: str) -> str:
        """The independence group of a source: its `group` when set, else the sid itself."""
        return self.by_sid[sid].get("group") or sid

    def roles(self) -> Dict[str, str]:
        return {sid: self.role(sid) for sid in self.by_sid}

    def resolve_sid(self, prefix: str) -> str:
        matches = [sid for sid in self.by_sid if sid.startswith(prefix)]
        if not prefix or len(matches) != 1:
            raise Usage(f"source {prefix!r} matches {len(matches)} sources in {self.label}")
        return matches[0]

    def select(self, roles: Tuple[str, ...], sid: Optional[str] = None) -> LazyDocs:
        """The documents to search: one source by sid (roles ignored), or every source whose role
        is in roles."""
        if sid:
            return LazyDocs({sid: self.raws[sid]}, self._folded)
        keep = {s: r for s, r in self.raws.items() if self.role(s) in roles}
        return LazyDocs(keep, self._folded)

    def evidence_docs(self) -> LazyDocs:
        return self.select(("evidence",))


def validate_manifest(root: Path) -> Tuple[dict, str]:
    """The manifest as a dict plus the sha256 of its bytes. Every shape defect is a refusal."""
    manifest_path = root / MANIFEST_NAME
    if not root.is_dir():
        raise Refused(f"no corpus at {root}")
    if not manifest_path.is_file():
        raise Refused(f"no {MANIFEST_NAME} in {root}")
    try:
        data = manifest_path.read_bytes()
        manifest = json.loads(decode(data))
    except (OSError, ValueError) as exc:
        raise Refused(f"unreadable manifest {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise Refused(f"malformed manifest {manifest_path}: not an object")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise Refused(f"manifest schema {manifest.get('schema')!r} is not {MANIFEST_SCHEMA}")
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise Refused(f"empty corpus: {manifest_path} lists no sources")
    if manifest.get("complete") is not True:
        raise Refused("corpus is incomplete (a fetch failed); run `dump --refresh`")
    if manifest.get("count") != len(sources):
        raise Refused(f"manifest count {manifest.get('count')} != {len(sources)} listed sources")
    seen = set()
    for i, s in enumerate(sources, 1):
        if not isinstance(s, dict):
            raise Refused(f"source #{i} in the manifest is not an object")
        sid = s.get("sid")
        if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
            raise Refused(f"source #{i} has a malformed sid {sid!r}")
        if sid in seen:
            raise Refused(f"sid {sid[:8]} appears twice in the manifest")
        seen.add(sid)
        if s.get("file") != f"{CORPUS_SUBDIR}/{sid}.txt":
            raise Refused(f"source {sid[:8]} names file {s.get('file')!r}; the only allowed location is "
                          f"{CORPUS_SUBDIR}/{sid}.txt")
        if not isinstance(s.get("sha256"), str):
            raise Refused(f"source {sid[:8]} has no sha256")
        if "role" in s and s["role"] not in ROLES:
            raise Refused(f"source {sid[:8]} has role {s['role']!r}; allowed: {ROLES}")
        if s.get("group") is not None and (not isinstance(s["group"], str) or not GROUP_RE.fullmatch(s["group"])):
            raise Refused(f"source {sid[:8]} has a malformed group {s.get('group')!r}")
    if manifest.get("content_sha") != content_sha(sources):
        raise Refused("manifest content_sha does not match its own sources (edited manifest)")
    if "stable_content_sha" in manifest and manifest["stable_content_sha"] != content_sha(sources, "stable_sha256"):
        raise Refused("manifest stable_content_sha does not match its own sources (edited manifest)")
    return manifest, sha256_bytes(data)


def validate_files(root: Path, sources: List[dict]) -> Dict[str, str]:
    """Read every source file, refusing on a missing, unlisted, oversized, drifted, zero-byte or
    letterless (non-excluded) source. Returns sid -> raw text."""
    corpus_dir = root / CORPUS_SUBDIR
    on_disk = sorted(p.name for p in corpus_dir.glob("*.txt")) if corpus_dir.is_dir() else []
    expected = sorted(f"{s['sid']}.txt" for s in sources)
    if on_disk != expected:
        missing = sorted(set(expected) - set(on_disk))
        extra = sorted(set(on_disk) - set(expected))
        raise Refused(f"corpus has {len(on_disk)} of {len(expected)} source files "
                      f"(missing {[m[:8] for m in missing]}, unlisted {[e[:8] for e in extra]})")
    raws: Dict[str, str] = {}
    for s in sources:
        sid = s["sid"]
        path = corpus_dir / f"{sid}.txt"
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise Refused(f"source {sid[:8]} is not a regular file")
            if info.st_size > MAX_SOURCE_BYTES:
                raise Refused(f"source {sid[:8]} is {info.st_size} bytes, over the {MAX_SOURCE_BYTES} cap")
            data = path.read_bytes()
            text = decode(data)
        except OSError as exc:
            raise Refused(f"cannot read source {sid[:8]}: {exc}") from exc
        excluded = s.get("role") == "excluded"
        if not data and not excluded:
            raise Refused(f"zero-byte source file {sid[:8]}; an absence over it is meaningless. Refetch it or "
                          "set its role to excluded.")
        if sha256_bytes(data) != s["sha256"]:
            raise Refused(f"source {sid[:8]} does not match its manifest sha256 (drifted or edited)")
        if isinstance(s.get("stable_sha256"), str) and sha256_bytes(encode(stable_text(text))) != s["stable_sha256"]:
            raise Refused(f"source {sid[:8]} does not match its manifest stable_sha256 (edited manifest)")
        if not excluded and not et.has_alnum(text):
            raise Refused(f"source {sid[:8]} holds no letters or digits (an empty extraction); refetch it or "
                          "set its role to excluded.")
        raws[sid] = text
    return raws


def load_corpus(root: Path) -> Corpus:
    """Validate and load a corpus. Every failure is a refusal (exit 3), never an empty search.
    Files are read and hashed eagerly (about 30 ms for 10 MB); folding is deferred to first use."""
    manifest, manifest_sha = validate_manifest(root)
    raws = validate_files(root, manifest["sources"])
    return Corpus(root, manifest, manifest_sha, raws)


def corpus_root(args: argparse.Namespace) -> Path:
    if getattr(args, "corpus", None):
        return Path(args.corpus).expanduser()
    if getattr(args, "notebook", None):
        return notebook_dir(args.notebook)
    raise Usage("pass --notebook NB or --corpus DIR")


def roles_arg(value: str) -> Tuple[str, ...]:
    if value == "all":
        return ROLES
    roles = tuple(r.strip() for r in value.split(",") if r.strip())
    bad = [r for r in roles if r not in ROLES]
    if bad or not roles:
        raise Usage(f"--role takes all or a comma list of {ROLES}; got {value!r}")
    return roles


def add_corpus_opts(p: argparse.ArgumentParser, suppress: bool = False) -> None:
    """The options every evidence verb takes. `suppress` is for a sub-verb under a parser that already carries them
    (`ask show`): with SUPPRESS defaults only values given after the sub-verb copy back into the namespace, so
    `ask --notebook NB show A1` keeps the notebook (argparse copies a sub-verb's whole namespace, defaults included)."""
    kw = {"default": argparse.SUPPRESS} if suppress else {}
    g = p.add_mutually_exclusive_group()
    g.add_argument("--notebook", **kw)
    g.add_argument("--corpus", help="a notebook evidence dir (holds corpus-manifest.json and corpus/)", **kw)
    p.add_argument("--context", type=int, **(kw or {"default": 120}))
    p.add_argument("--json", action="store_true", **kw)


def manifest_path(root: Path) -> Path:
    return root / MANIFEST_NAME


def dump_lock_path(nb_dir: Path) -> Path:
    """The per-notebook dump lock (beside the notebook dir); taken before the registry lock when a
    command needs both (see evidence_io lock order)."""
    return nb_dir.parent / f".{nb_dir.name}.dump.lock"


# --------------------------------------------------------------------------- select_span


class SpanError(Exception):
    """A phrase did not resolve to exactly one whole-word span. `hits` carries what was found."""

    exit_code = 4

    def __init__(self, message: str, hits: Optional[List[et.Hit]] = None, tier: str = ""):
        super().__init__(message)
        self.hits = hits or []
        self.tier = tier


class NoSpan(SpanError):
    exit_code = 5


class Ambiguous(SpanError):
    exit_code = 4


class Partial(SpanError):
    exit_code = 4


def select_span(corpus: Corpus, sid: str, find: str, occurrence: Optional[int] = None,
                allow_fuzzy: bool = False) -> Tuple[et.Hit, int]:
    """The one span a find-phrase names in one source: (hit, total spans at that tier).

    Exactly the `locate` rules, so `claim add --find` and `claim import` extract quotes under the
    same policy as the CLI: strongest tier that matches, whole-word spans only (Partial otherwise),
    one span unless --occurrence picks among several (Ambiguous otherwise), NoSpan when nothing
    matches at the allowed tiers."""
    if not find or not find.strip():
        raise Usage("--find must not be empty")
    tier, hits = et.locate(find, corpus.select(ROLES, sid), allow_fuzzy=allow_fuzzy)
    if not hits:
        raise NoSpan(f"NO SPAN: {find!r} does not locate in {sid[:8]} at EXACT or NORMALIZED"
                     + (" or FUZZY" if allow_fuzzy else " (FUZZY not allowed; pass --allow-fuzzy)"))
    if not hits[0].boundary_ok:
        raise Partial(f"PARTIAL: {find!r} occurs in {sid[:8]} only inside a longer word or number "
                      f"({len(hits)} span(s) at {tier}); a quote must start and end on a word boundary",
                      hits, str(tier))
    if occurrence is None and len(hits) > 1:
        raise Ambiguous(f"AMBIGUOUS: {find!r} matches {len(hits)} spans in {sid[:8]} at {tier}; pass "
                        f"--occurrence K (1..{len(hits)}) or a longer --find", hits, str(tier))
    k = 1 if occurrence is None else occurrence
    if not 1 <= k <= len(hits):
        raise Usage(f"--occurrence {k} out of range 1..{len(hits)}")
    return hits[k - 1], len(hits)


def segment_label(s: dict) -> str:
    """EXACT, NORMALIZED:fi>f, FUZZY: the tier label of a stored segment dict."""
    variant = s.get("variant")
    return s["tier"] if variant in (None, "base") else f"{s['tier']}:{variant}"
