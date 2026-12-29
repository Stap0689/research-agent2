# OPEN-SOURCE-RESEARCH-AGENT-2-REFERENCE

**Status:** Active (public distribution)
**Last Major Update:** 2026-12-29
**Harness Version:** n/a — this is a public skills repo; harness conventions apply on the private development side only

---

## 1. Purpose & Scope

Public distribution of research-agent2, the evidence-flow version. The session dispatches, worker subagents judge
answers, witness subagents grade claims against the source text, and hooks enforce the flow.

## 2. Layout

| Path | Role |
|------|------|
| `research-agent2/` | The skill, method, protocol and rule list |
| `notebooklm/` | The NotebookLM skill |
| `engine/` | Installs to `~/projects/research-agent/control-plane/scripts/` |
| `hooks/` | Installs to `~/.claude/hooks/` |
| `tests/` | Runs the hooks and engine in a temporary home |

## 3. Constraints

- Standard library only. macOS, Linux or WSL.
- The hooks and recorder find the engine from the password-database home, so the install path is fixed.
- The ask path runs only `~/.local/bin/notebooklm`.
- `witness-gate` and `completeness-gate` deny evidence-flow calls when the engine can't load, and pass everything else.
- No employer names, personal names, private paths or private-project content.

## 6. Plan History (Closed Plans, Chronological)

None — this distribution tracks upstream skill revisions via git history, not phased plans.

---

## 7. Open Plans

None — contribution workflow TBD.

---

## 8. ADR Index

None yet. `_design/adrs/` reserved for architectural decisions about the public distribution.

---

## 9. Migration Notes

### 2026-12-29: Evidence-flow release

Replaced the observer model with the evidence-flow build (snapshot of 2026-11-19).

- `observer/` and `quality-gates/` are gone. Their jobs moved to `engine/` and `hooks/`. `persona-guard.py` was kept.
- The snapshot lacked `witness-gate`, `completeness-gate` and `witness-reinject`. They were rewritten as shims over
  `engine/gate_policy.py`, following the interface that module documents.
- `notebooklm/` moved from 0.8.2 to 0.8.7 and was shortened, with details in `references/`.
- `INSTALL-WINDOWS.md` was removed. The new engine needs `fcntl` and `pwd`, so Windows needs WSL.
- The private synthesis protocol is still excluded, and the sanitized question examples were kept.

### 2026-09-23 — Rebrand + notebooklm-py 0.8.2 sync

Brought the vendored `notebooklm/SKILL.md` and the `NOTEBOOKLM-INTEGRATION.md`
appendix current with upstream notebooklm-py through **v0.8.2**:

- **Rebrand.** NotebookLM is now **Gemini Notebook** (Google, July 2026); same
  product and service, package keeps the `notebooklm-py` name. Added a rebrand
  callout to the corpus skill and the discovery description.
- **Host change.** As of 0.8.1 the default host moved from
  `notebooklm.google.com` to `notebook.google.com` (old host still resolves).
  Documented the version floor (`0.8.1+`) that fixes intermittent connection
  failures on the retired host.
- **New commands** documented where relevant to research: `source search`
  (ranked passage search — woven into the integration appendix as a
  triangulation/linchpin verification aid), `research discover`, `collection`
  group, `copy`, and research/chat cancellation.
- **Auth + storage.** Preferred `auth check --test --json` (`.status == "ok"`);
  noted the automatic migration to `~/.notebooklm/profiles/default/` and the
  `AuthTokens` → `from_storage()` deprecation.
- **Deep-research waits** now default to 1,800s upstream, which mitigates the
  documented import-duplication retry loop; explicit `--timeout` guidance kept.

Backend decision: stays on the **Web (cookie) backend**. The 0.8.2 Android
backend is noted as a future option, not adopted here (untested in this repo).
No version pin changed — install remains latest-tag/PyPI.

### 2026-07-13 — Initial public export

Sanitized export of the private research-agent2 (observer model) work into a
standalone public repository, mirroring the structure of the v1
open-source-research-agent distribution. Observer scripts were genericized: the
`RESEARCH_AGENT_HOME` default was changed from a personal `~/projects/research-agent`
path to a neutral `~/research-agent`, and help-text paths were reduced to bare
`witness.py`. Methodology appendices were sourced from the already-sanitized v1
public package (not the private ra2 copies, which carried enterprise worked
examples). The private synthesis-pass protocol was excluded and its stub
reference removed.

---

*Master reference is the semantic single source of truth for this public distribution. Private development state lives off-repo.*
