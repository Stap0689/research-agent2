#!/usr/bin/env python3
"""Research agent source audit: classify, delete hard-rejects, record to notebook-index.json.

Usage:
  source-audit.py --notebook <ID> [--dry-run] [--skip-delete] [--check-markdown]

Actions:
  1. Fetch source list via notebooklm source list --json --notebook <ID>
  2. Domain-match each source against hard-reject patterns
  3. Domain-match against Tier 5 flag patterns
  4. Check MARKDOWN sources for laundered hard-reject references (--check-markdown)
  5. Delete hard-reject sources (unless --dry-run or --skip-delete)
  6. Record per-source classification to notebook-index.json
  7. Set source_audit.completed = true in notebook-index.json
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

VERSION = "1.1"

NOTEBOOK_INDEX_PATH = Path.home() / "projects" / "research-agent" / "observability" / "notebook-index.json"

HARD_REJECT_PATTERNS = [
    re.compile(r"(?:^|://)(?:www\.)?reddit\.com"),
    re.compile(r"(?:^|://)(?:www\.)?stackoverflow\.com"),
    re.compile(r"(?:^|://)(?:www\.)?[\w-]*\.stackexchange\.com"),
    re.compile(r"(?:^|://)(?:www\.)?geeksforgeeks\.org"),
    re.compile(r"(?:^|://)(?:www\.)?scribd\.com"),
    re.compile(r"(?:^|://)(?:www\.)?youtube\.com"),
    re.compile(r"(?:^|://)(?:www\.)?youtu\.be"),
    re.compile(r"(?:^|://)(?:www\.)?tiktok\.com"),
    re.compile(r"(?:^|://)(?:www\.)?linkedin\.com/(?:posts|pulse)"),
    re.compile(r"(?:^|://)(?:www\.)?(?:twitter|x)\.com/"),
    re.compile(r"(?:^|://)(?:www\.)?quora\.com"),
    re.compile(r"(?:^|://)(?:www\.)?emergentmind\.com"),
]

TIER5_FLAG_PATTERNS = [
    re.compile(r"(?:^|://)(?:www\.)?dzone\.com"),
    re.compile(r"(?:^|://)(?:www\.)?dev\.to"),
    re.compile(r"(?:^|://)(?:www\.)?hackernoon\.com"),
    re.compile(r"(?:^|://)(?:www\.)?towardsdatascience\.com"),
    re.compile(r"(?:^|://)(?:www\.)?analyticsvidhya\.com"),
    re.compile(r"(?:^|://)(?:www\.)?medium\.com"),
    re.compile(r"(?:^|://)(?:www\.)?substack\.com"),
]

# ---------------------------------------------------------------------------
# Positive tier allowlist. Maps a domain (or parent domain) to its credibility
# tier per research-agent2/methodology/SOURCE-QUALITY.md. Matching is suffix-based:
# a source hostname matches domain D if host == D or host endswith "." + D.
# Tiers 1-3 count toward the pre-Q&A corpus minimum; Tier 4 does not.
#
# This list is the single knob that decides what "counts." Keep it broad enough
# that a legitimate corpus clears the minimum, but never add blogs/aggregators
# here -- those belong on the hard-reject or Tier-5 lists above.
# ---------------------------------------------------------------------------
DOMAIN_TIER_MAP: dict[str, int] = {
    # Tier 1 -- flagship multidisciplinary / systematic-review venues
    "nature.com": 1, "science.org": 1, "sciencemag.org": 1, "cell.com": 1,
    "thelancet.com": 1, "nejm.org": 1, "pnas.org": 1, "cochranelibrary.com": 1,
    "bmj.com": 1, "jamanetwork.com": 1,
    # Tier 2 -- peer-reviewed journals, major publishers, top CS venues, think tanks
    "ieee.org": 2, "ieeexplore.ieee.org": 2, "acm.org": 2, "dl.acm.org": 2,
    "springer.com": 2, "link.springer.com": 2,
    "sciencedirect.com": 2, "wiley.com": 2, "onlinelibrary.wiley.com": 2,
    "tandfonline.com": 2, "sagepub.com": 2, "journals.sagepub.com": 2,
    "mdpi.com": 2, "frontiersin.org": 2, "plos.org": 2, "journals.plos.org": 2,
    "elifesciences.org": 2, "oup.com": 2, "academic.oup.com": 2, "cambridge.org": 2,
    "aaai.org": 2, "neurips.cc": 2, "proceedings.neurips.cc": 2, "mlr.press": 2,
    "proceedings.mlr.press": 2, "openreview.net": 2, "aclanthology.org": 2,
    "iclr.cc": 2, "proceedings.iclr.cc": 2, "icml.cc": 2, "proceedings.icml.cc": 2,
    "jmlr.org": 2, "usenix.org": 2, "rand.org": 2, "nationalacademies.org": 2,
    "nap.edu": 2, "annualreviews.org": 2, "royalsocietypublishing.org": 2,
    # Tier 3 -- preprints, government, standards, institutional, established labs
    "arxiv.org": 3, "biorxiv.org": 3, "medrxiv.org": 3, "ssrn.com": 3,
    "preprints.org": 3, "osf.io": 3,
    "iso.org": 3, "ietf.org": 3, "rfc-editor.org": 3, "w3.org": 3,
    "semanticscholar.org": 3, "who.int": 3, "oecd.org": 3, "worldbank.org": 3,
    "europa.eu": 3, "research.google": 3, "ai.googleblog.com": 3,
    "deepmind.com": 3, "ai.meta.com": 3, "distill.pub": 3,
    # Tier 3 -- authoritative threat-intel / security frameworks. MITRE ATT&CK is
    # the canonical adversary-TTP taxonomy (gov-funded FFRDC); FIRST publishes CVSS
    # and the incident-response standards. ENISA (europa.eu) already matches above.
    "attack.mitre.org": 3, "mitre.org": 3, "first.org": 3,
    # Tier 2 -- hardware / protocol standards bodies publishing the primary
    # specification itself (not commentary on it), plus peer-reviewed security
    # and digital-forensics venues. usb.org is the USB Implementers Forum: the
    # normative source for device descriptors, HID class definitions and
    # enumeration behavior.
    "usb.org": 2, "compliance.usb.org": 2, "usb-if.org": 2,
    "computer.org": 2, "dfrws.org": 2, "ndss-symposium.org": 2,
    "ieee-security.org": 2, "petsymposium.org": 2, "sigsac.org": 2,
    # Tier 3 -- first-party platform engineering documentation. These are the
    # authoritative reference for OS-level device, driver and telemetry APIs;
    # they are vendor-published but normative and carry no sales function.
    "learn.microsoft.com": 3, "docs.microsoft.com": 3, "developer.apple.com": 3,
    "support.apple.com": 3, "kernel.org": 3, "docs.kernel.org": 3,
    "man7.org": 3, "lwn.net": 3, "usbguard.github.io": 3, "beyondlogic.org": 3,
    # Tier 3 -- established security research conferences with review committees.
    "media.blackhat.com": 3, "blackhat.com": 3, "conference.hitb.org": 3,
    "def.camp": 3, "recon.cx": 3, "troopers.de": 3,
    # Tier 3 -- additional preprint servers.
    "techrxiv.org": 3, "eprint.iacr.org": 3,
    # Tier 2 -- accounting / auditing / financial-reporting standard setters.
    # These publish the authoritative primary standards themselves, not commentary.
    "fasb.org": 2, "ifrs.org": 2, "pcaobus.org": 2, "gasb.org": 2,
    "iasplus.com": 2, "sec.gov": 2,
    # Tier 3 -- professional bodies issuing practice guidance and frameworks
    "aicpa.org": 3, "aicpa-cima.com": 3, "coso.org": 3, "isaca.org": 3,
    "theiia.org": 3, "ifac.org": 3, "imanet.org": 3, "treasurers.org": 3,
    "cimaglobal.com": 3, "icaew.com": 3, "accaglobal.com": 3, "nacdonline.org": 3,
    # Tier 3 -- Big 4 / accounting-firm TECHNICAL research libraries only.
    # Deliberately scoped to the technical-library subdomains: the parent
    # marketing domains (www.pwc.com, www.ey.com, www.deloitte.com, kpmg.com)
    # mix methodology with sales collateral and stay unclassified on purpose.
    "dart.deloitte.com": 3, "viewpoint.pwc.com": 3,
    # Tier 3 -- open academic repositories and non-US institutional archives.
    # The .edu/.ac.uk suffix rules miss most European university repositories.
    "diva-portal.org": 3, "core.ac.uk": 3, "econstor.eu": 3, "repec.org": 3,
    "ideas.repec.org": 3, "ssoar.info": 3, "theseus.fi": 3, "doria.fi": 3,
    "jyu.fi": 3, "cbs.dk": 3, "lut.fi": 3, "hal.science": 3, "zenodo.org": 3,
    "narcis.nl": 3, "dspace.mit.edu": 3, "oapen.org": 3, "jstor.org": 3,
    "utwente.nl": 3, "tudelft.nl": 3, "aalto.fi": 3, "unl.pt": 3, "lu.se": 3,
    "tdl.org": 3, "figshare.com": 3, "ora.ox.ac.uk": 3, "openaire.eu": 3,
    # Tier 2 -- additional peer-reviewed publishers / scholarly societies
    "emerald.com": 2, "aeaweb.org": 2, "aisnet.org": 2, "aisel.aisnet.org": 2,
    "informs.org": 2, "pubsonline.informs.org": 2, "misq.org": 2,
    # Tier 4 -- refereed expert-opinion venues (accepted, but do NOT count toward the minimum)
    "hbr.org": 4, "sloanreview.mit.edu": 4, "cacm.acm.org": 4,
    # Tier 4 -- management-consultancy research imprints. Real data and
    # methodology at times, but commercially interested and unrefereed:
    # usable to fill gaps, never to anchor a conclusion or clear the minimum.
    "bcg.com": 4, "mckinsey.com": 4, "bain.com": 4,
}

# Domain suffixes classified structurally (checked after the exact map misses).
# .gov / .edu / .ac.* are government / academic-institutional -> Tier 3.
SUFFIX_TIER_MAP: list[tuple[str, int]] = [
    (".gov", 3), (".edu", 3), (".ac.uk", 3), (".edu.au", 3), (".gov.uk", 3),
    (".mil", 3), (".int", 3), (".edu.hk", 3), (".edu.sg", 3), (".ac.nz", 3),
    (".ac.jp", 3), (".edu.cn", 3),
]

GENERIC_TITLE_RE = re.compile(
    r"^(?:The |A |An |Advancing |Synergistic |Systems |Comprehensive |Cognitive )"
    r"|(?:Architecture|Framework|Overview|Survey|Analysis) (?:of|for|in) ",
    re.IGNORECASE,
)

HARD_REJECT_CONTENT_PATTERNS = [
    re.compile(r"reddit\.com/r/", re.IGNORECASE),
    re.compile(r"stackoverflow\.com/questions/", re.IGNORECASE),
    re.compile(r"youtube\.com/watch", re.IGNORECASE),
    re.compile(r"(?:twitter|x)\.com/\w+/status/", re.IGNORECASE),
    re.compile(r"quora\.com/", re.IGNORECASE),
]


def extract_domain(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
        return parsed.hostname
    except Exception:
        return None


def is_hard_reject(url: str) -> bool:
    for pattern in HARD_REJECT_PATTERNS:
        if pattern.search(url):
            return True
    return False


def is_tier5_flag(url: str) -> bool:
    for pattern in TIER5_FLAG_PATTERNS:
        if pattern.search(url):
            return True
    return False


def classify_domain_tier(domain: str | None) -> int | None:
    """Map a hostname to a credibility tier (1-4) via the positive allowlist.

    Returns the tier int if the domain (or a parent domain) is recognized, else
    None -- an unclassified domain that survived hard-reject/Tier-5 pruning but is
    not on the allowlist. None deliberately does NOT count toward the Tier 1-3
    minimum: the gate enforces recognized quality, not merely 'not obviously junk'.
    """
    if not domain:
        return None
    host = domain.lower().lstrip(".")
    # Exact / parent-domain match against the allowlist (suffix-aware).
    for d, tier in DOMAIN_TIER_MAP.items():
        d = d.lower()
        if host == d or host.endswith("." + d):
            return tier
    # Structural suffix classification (.gov/.edu/.mil/...).
    for suffix, tier in SUFFIX_TIER_MAP:
        if host.endswith(suffix):
            return tier
    return None


def _cli() -> str:
    """The notebooklm executable: the installed ~/.local/bin/notebooklm under the password-database home first
    (the CLI nblm.trusted_cli_path names; the Claude Code tool shell's PATH lacks it, T-0002-f-20), PATH only
    when it is missing. This script deletes sources and records the audit research-qa-gate trusts."""
    installed = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "bin" / "notebooklm"
    if installed.exists():
        return str(installed)
    return shutil.which("notebooklm") or "notebooklm"


def fetch_sources(notebook_id: str) -> list[dict]:
    try:
        result = subprocess.run(
            [_cli(), "source", "list", "--json", "--notebook", notebook_id],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            print(f"ERROR: notebooklm source list failed: {result.stderr.strip()}", file=sys.stderr)
            return []
        data = json.loads(result.stdout)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("sources", data.get("items", []))
        return []
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        print(f"ERROR: fetch_sources: {e}", file=sys.stderr)
        return []


def fetch_fulltext(notebook_id: str, source_id: str) -> str | None:
    try:
        result = subprocess.run(
            [_cli(), "source", "fulltext", source_id, "--json", "--notebook", notebook_id],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        if isinstance(data, str):
            return data
        if isinstance(data, dict):
            return data.get("text", data.get("content", data.get("fulltext", "")))
        return None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


def check_markdown_provenance(notebook_id: str, source: dict) -> list[str]:
    """For MARKDOWN/uploaded sources, retrieve fulltext and scan for hard-reject references."""
    flags: list[str] = []
    source_id = source.get("id", source.get("source_id", ""))
    title = source.get("title", "")

    if not source.get("url") and not source.get("web_url"):
        flags.append("no_url")

    if GENERIC_TITLE_RE.search(title):
        flags.append("generic_title")

    fulltext = fetch_fulltext(notebook_id, source_id)
    if fulltext is None:
        flags.append("fulltext_unavailable")
        return flags

    char_count = len(fulltext)
    if char_count > 20000:
        flags.append("high_char_count")

    first_500 = fulltext[:500].lower()
    if not any(marker in first_500 for marker in ["author", "by ", "written by", "et al"]):
        flags.append("no_author")

    for pattern in HARD_REJECT_CONTENT_PATTERNS:
        if pattern.search(fulltext):
            domain_match = pattern.pattern.split(r"\.")[0].split(r"/")[-1]
            flags.append(f"references_{domain_match}")

    return flags


def classify_source(source: dict, notebook_id: str, check_markdown: bool = False) -> dict:
    """Return audit record for a single source."""
    source_id = source.get("id", source.get("source_id", ""))
    title = source.get("title", "")
    url = source.get("url", source.get("web_url", ""))
    source_type = source.get("type", source.get("source_type", "UNKNOWN")).upper()

    domain = extract_domain(url)
    flags: list[str] = []
    decision = "accept"
    tier = None

    if url and is_hard_reject(url):
        decision = "hard_reject"
        flags.append("hard_reject_domain")
    elif url and is_tier5_flag(url):
        tier = 5
        flags.append("tier5_domain")
    elif url:
        tier = classify_domain_tier(domain)
        if tier is None:
            flags.append("unclassified_domain")
        else:
            flags.append(f"tier{tier}_domain")
    elif source_type in ("MARKDOWN", "TEXT", "UNKNOWN"):
        # No URL -- uploaded doc (often the subject document of an evaluation task).
        # Stays tier=None so it never counts toward the Tier 1-3 corpus minimum.
        flags.append("no_url")
        if check_markdown:
            md_flags = check_markdown_provenance(notebook_id, source)
            flags.extend(md_flags)
            if any(f.startswith("references_") for f in md_flags):
                decision = "hard_reject"
                flags.append("laundered_reference")

    return {
        "source_id": source_id,
        "title": title,
        "url": url or None,
        "source_type": source_type,
        "tier": tier,
        "domain": domain,
        "decision": decision,
        "flags": flags,
    }


def delete_source(notebook_id: str, source_id: str) -> bool:
    try:
        result = subprocess.run(
            [_cli(), "source", "delete", source_id, "--yes", "--notebook", notebook_id],
            capture_output=True, text=True, timeout=60,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


_TOPIC_STOP = frozenset("""about above after again against also among another around because been before being below
between both could does doing down during each from further having here into more most much must off once only other
over same should some such than that their them then there these they this those through under until very what when
where which while whom whose will with within would your research study paper analysis review approach using based
toward towards""".split())


def _topic_words(text: str) -> set[str]:
    """Content words for the topic hint: lowercase alphanumeric tokens of 4+ chars, a tiny stoplist, light stemming."""
    out = set()
    for tok in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(tok) < 4 or tok in _TOPIC_STOP:
            continue
        if tok.endswith("ies") and len(tok) > 4:
            tok = tok[:-3] + "y"              # studies -> study, as evidence_lint.stem does (a different stemmer
        else:                                 # on purpose: this script runs standalone, without the evidence stack)
            for suffix in ("ations", "ation", "ing", "es", "ed", "s"):
                if tok.endswith(suffix) and len(tok) - len(suffix) >= 4:
                    tok = tok[:-len(suffix)]
                    break
        out.add(tok)
    return out


def central_question(notebook_id: str) -> str | None:
    """The notebook's recorded central question (scope-recorded), or None before it is recorded."""
    _, entries = load_notebook_index()
    for entry in entries:
        if isinstance(entry, dict) and entry.get("notebook_id") == notebook_id:
            q = entry.get("central_question")
            return str(q) if q else None
    return None


def topic_hints(per_source: list[dict], question: str | None) -> list[dict]:
    """Accepted sources whose title shares no content word with the central question (T-0002-g-27: 'Dog vaccination
    against rabies' survived the G1 audit and a witness cited it). A hint only; the audit never deletes on topic."""
    if not question:
        return []
    q_words = _topic_words(question)
    if not q_words:
        return []
    return [r for r in per_source if r["decision"] == "accept" and r.get("title")
            and not (_topic_words(r["title"]) & q_words)]


def load_notebook_index() -> tuple[list | dict, list[dict]]:
    """Load notebook-index.json, return (raw_data, entries_list)."""
    if not NOTEBOOK_INDEX_PATH.is_file():
        return [], []
    try:
        data = json.loads(NOTEBOOK_INDEX_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return [], []
    if isinstance(data, list):
        return data, data
    if isinstance(data, dict):
        entries = data.get("notebooks", data.get("entries", []))
        if isinstance(entries, list):
            return data, entries
    return data, []


def update_notebook_index(notebook_id: str, audit_result: dict) -> bool:
    """Merge audit_result into the notebook entry in notebook-index.json."""
    raw_data, entries = load_notebook_index()
    for entry in entries:
        if isinstance(entry, dict) and entry.get("notebook_id") == notebook_id:
            entry["source_audit"] = audit_result
            break
    else:
        print(f"WARNING: notebook {notebook_id} not found in index, cannot record audit", file=sys.stderr)
        return False
    try:
        NOTEBOOK_INDEX_PATH.write_text(json.dumps(raw_data, indent=2) + "\n")
        return True
    except OSError as e:
        print(f"ERROR: writing notebook-index.json: {e}", file=sys.stderr)
        return False


def run_audit(notebook_id: str, dry_run: bool = False, skip_delete: bool = False, check_markdown: bool = False) -> dict:
    print(f"Auditing notebook {notebook_id}...")
    sources = fetch_sources(notebook_id)
    if not sources:
        print("No sources found or fetch failed.")
        return {"completed": False, "error": "no_sources_or_fetch_failed"}

    print(f"Found {len(sources)} sources. Classifying...")

    per_source: list[dict] = []
    hard_rejects: list[dict] = []

    for s in sources:
        record = classify_source(s, notebook_id, check_markdown=check_markdown)
        per_source.append(record)
        if record["decision"] == "hard_reject":
            hard_rejects.append(record)

    print(f"Classification complete: {len(hard_rejects)} hard-reject(s) found.")

    deleted_count = 0
    if hard_rejects and not dry_run and not skip_delete:
        print(f"Deleting {len(hard_rejects)} hard-reject source(s)...")
        for i, reject in enumerate(hard_rejects):
            sid = reject["source_id"]
            print(f"  [{i+1}/{len(hard_rejects)}] Deleting {sid} ({reject['title'][:60]})")
            if delete_source(notebook_id, sid):
                reject["decision"] = "hard_reject_deleted"
                deleted_count += 1
            else:
                reject["decision"] = "hard_reject_delete_failed"
                print(f"    FAILED to delete {sid}", file=sys.stderr)
            if i < len(hard_rejects) - 1:
                time.sleep(2.5)
    elif hard_rejects and dry_run:
        print("DRY RUN: would delete:")
        for r in hard_rejects:
            print(f"  - {r['source_id']}: {r['title'][:60]} ({r['domain']})")
    elif hard_rejects and skip_delete:
        print("SKIP-DELETE: hard-rejects identified but not deleted.")

    tier_dist = {"tier_1": 0, "tier_2": 0, "tier_3": 0, "tier_4": 0,
                 "tier_5_excluded": 0, "unclassified": 0}
    unclassified_domains: list[str] = []
    for r in per_source:
        if r["decision"] in ("hard_reject", "hard_reject_deleted"):
            tier_dist["tier_5_excluded"] += 1
            continue
        t = r.get("tier")
        if t == 1:
            tier_dist["tier_1"] += 1
        elif t == 2:
            tier_dist["tier_2"] += 1
        elif t == 3:
            tier_dist["tier_3"] += 1
        elif t == 4:
            tier_dist["tier_4"] += 1
        elif t == 5:
            tier_dist["tier_5_excluded"] += 1
        else:
            tier_dist["unclassified"] += 1
            if "no_url" not in r.get("flags", []) and r.get("domain"):
                unclassified_domains.append(r["domain"])

    # Duplicate detection (the research-wait --import-all re-import bug). Group
    # surviving sources by normalized URL, falling back to title. Any key with
    # more than one source ID is a duplicate cluster.
    dup_keys: dict[str, list[str]] = {}
    for r in per_source:
        if r["decision"] in ("hard_reject", "hard_reject_deleted"):
            continue
        key = (r.get("url") or r.get("title") or "").strip().lower()
        if key:
            dup_keys.setdefault(key, []).append(r["source_id"])
    duplicate_groups = {k: ids for k, ids in dup_keys.items() if len(ids) > 1}
    duplicate_extra = sum(len(ids) - 1 for ids in duplicate_groups.values())

    md_checked = check_markdown
    md_flagged = sum(1 for r in per_source if "no_url" in r.get("flags", []) and any(f.startswith("references_") for f in r.get("flags", [])))
    off_topic = topic_hints(per_source, central_question(notebook_id))

    audit_result = {
        "completed": True,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "auditor": f"research-qa-source-audit v{VERSION}",
        "total_sources": len(sources),
        "hard_rejects_found": len(hard_rejects),
        "hard_rejects_deleted": deleted_count,
        "markdown_provenance_checked": md_checked,
        "markdown_flagged": md_flagged,
        "tier_distribution": tier_dist,
        "effective_tier_1_3": tier_dist["tier_1"] + tier_dist["tier_2"] + tier_dist["tier_3"],
        "unclassified_count": tier_dist["unclassified"],
        "duplicate_clusters": len(duplicate_groups),
        "duplicate_extra_sources": duplicate_extra,
        "check_topic": [r["source_id"] for r in off_topic],
        "per_source": per_source,
    }

    eff = audit_result["effective_tier_1_3"]
    print(f"\nAudit summary:")
    print(f"  Total sources: {len(sources)}")
    print(f"  Hard rejects found: {len(hard_rejects)}")
    print(f"  Hard rejects deleted: {deleted_count}")
    print(f"  Tier distribution: T1={tier_dist['tier_1']} T2={tier_dist['tier_2']} "
          f"T3={tier_dist['tier_3']} T4={tier_dist['tier_4']} "
          f"T5/rejected={tier_dist['tier_5_excluded']} unclassified={tier_dist['unclassified']}")
    print(f"  Effective Tier 1-3 (counts toward the >=15 gate): {eff}"
          f"  {'PASS' if eff >= 15 else 'BELOW MINIMUM'}")
    if duplicate_groups:
        print(f"  Duplicate clusters: {len(duplicate_groups)} "
              f"({duplicate_extra} redundant source(s) -- possible import-dedup bug)")
    if unclassified_domains:
        from collections import Counter
        top = Counter(unclassified_domains).most_common(12)
        print("  Unclassified domains (not counted -- add to DOMAIN_TIER_MAP if legitimate):")
        for dom, n in top:
            print(f"    - {dom}{f' (x{n})' if n > 1 else ''}")
    if md_checked:
        print(f"  MARKDOWN provenance checked: {md_checked}")
        print(f"  MARKDOWN flagged: {md_flagged}")
    for r in off_topic:
        print(f"  CHECK TOPIC {r['source_id'][:8]}: the title shares no content word with the central question "
              f"(a hint; delete it by hand if it is off-topic): {str(r['title'])[:100]!r}")

    if not dry_run:
        if update_notebook_index(notebook_id, audit_result):
            print(f"  Recorded to notebook-index.json")
        else:
            print(f"  WARNING: Failed to record to notebook-index.json", file=sys.stderr)
    else:
        print("  DRY RUN: notebook-index.json not updated.")

    return audit_result


def main() -> None:
    parser = argparse.ArgumentParser(description="Research agent source audit")
    parser.add_argument("--notebook", required=True, help="NotebookLM notebook ID")
    parser.add_argument("--dry-run", action="store_true", help="Classify only, no deletions or index updates")
    parser.add_argument("--skip-delete", action="store_true", help="Classify and record, but skip deletions")
    parser.add_argument("--check-markdown", action="store_true", help="Check MARKDOWN source provenance via fulltext")
    args = parser.parse_args()

    result = run_audit(
        notebook_id=args.notebook,
        dry_run=args.dry_run,
        skip_delete=args.skip_delete,
        check_markdown=args.check_markdown,
    )

    if result.get("completed"):
        sys.exit(0)
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
