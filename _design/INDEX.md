# Project Index: open-source-research-agent2

**Last Updated:** 2026-12-29
**Harness Version:** n/a (public distribution — harness conventions apply on the private development side)
**Active Plan:** None (contribution workflow TBD)
**Current Phase:** N/A

---

## Active Work

| Plan Folder | Phase | Status | Latest Handoff |
|-------------|-------|--------|----------------|
| — | — | — | — |

---

## Open Handoffs (awaiting next session)

- None.

---

## Recent ADRs (last 5)

- None yet. `_design/adrs/` reserved for public-distribution decisions.

---

## Key Files & Purposes (manually maintained)

| File | Purpose |
|------|---------|
| `research-agent2/SKILL.md` | The dispatcher's one-page instruction |
| `research-agent2/reference/OBSERVER-PROTOCOL.md` | The full evidence flow, by section |
| `research-agent2/critical-core.json` | The rules, and what enforces each |
| `research-agent2/methodology/` | The research method |
| `notebooklm/` | NotebookLM skill for notebooklm-py 0.8.7 |
| `engine/evidence.py`, `engine/witness.py` | Entry points |
| `engine/gate_policy.py` | Every rule behind `witness-gate`, `completeness-gate` and `witness-reinject` |
| `hooks/` | Eight Claude Code hooks |
| `tests/test_hooks.py` | Sandboxed end-to-end checks |

---

## Code Index Artifacts

- `_design/code-index.json`
- `_design/code-index-compact.md`

---

## Distribution Notes

This repo is a public skills distribution **with runtime code** (the engine
and hooks). It deliberately has **no `CLAUDE.md`** and **no `.claude/settings.json`** —
the repository is consumed as skills by end users, not developed against by Claude
Code, and it must not depend on private harness paths. Hook wiring is documented in
`INSTALL.md` for the consumer to add to their own `settings.json`.

This `INDEX.md` exists for structural parity with other harness-retrofit projects;
it is **not** `@import`ed from any CLAUDE.md (since there is none).

---

*This file is part of the canonical `_design/` tree documented in the private harness governance.*
