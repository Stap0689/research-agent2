---
name: research-agent2
description: EXPERIMENTAL observer-model fork of research-agent. The NotebookLM research methodology run as an evidence flow in which the session is a dispatcher: `flow next` prints the one command to run, fresh-context worker subagents judge every answer, lead and fix (their output applied as data by a recorder hook), and independent witness subagents grade what the research uses against the corpus text. Use when research accuracy is critical and must be provably followed. The stable /research-agent skill remains the production fallback.
---

# Research Agent 2: the dispatcher's page (plan 0006)

`EV` = `python3 ~/projects/research-agent/control-plane/scripts/evidence.py`; `W` = `.../scripts/witness.py`. Paths are absolute; never `cd` into the project to launch.

## The loop

1. `EV flow next --notebook <ID>`. It prints one command, why, and the protocol section a refusal of it belongs to.
2. Run that command.
3. If it built a manifest: spawn **one Explore subagent per manifest printed**, the 3-line `RA2-WITNESS v1` prompt verbatim and `model: <pin>` when the spawn line names one (nothing else on the Agent call). When the worker's task notification arrives, run `EV flow status` (it lists each `J<k>` result) or `EV flow next`; the recorder's `systemMessage` may not surface for a background spawn (G6).
4. `EV flow next` again. The one branch is yours: row 10 asks another question, or `flow next --closing` when the round's purpose is answered; once DISPOSE has run, `flow next` keeps the closing branch without the flag. A chase round (`purpose "chase: <thread>"`) runs asks aimed at the thread, cap 5, and may register corpus claims with no ask.

## Six standing rules

- **Never type a judgment.** No `round eval`, `claim grade`, `claim import`/`add`, `lead dispose`, `claim retire`, `finding add`, `territory propose --status`, split or successor by hand: the ASK, DISPOSE, REMEDIATE, COVER and FINDINGS workers do these and the recorder applies their output (`territory propose --from-verdict` and `phase reopen` are routing steps `flow next` prints, not judgments). Your typed judgments are counted on the record, not blocked; the number G5 drives to zero.
- **Never read an answer.** `ask` prints the grounding line and counts only. The next question comes from what `flow next` prints under the ask command: the last eval's five fields and the thin-spot leads. The registry is the mental model.
- **Cards go to the user.** `escalation show E<n>`: paste the card into your visible reply, then open with a **converging-or-stuck verdict** read from the card's trajectory lines (OPEN threads per COVER pass falling? each chase closing its thread? the cap and worst case named), then your recommendation with a **staged stop point** (the next measurable milestone, and what stopping now loses). "`continue` because it is the only option the tool applies" is not a recommendation. Ask with the option list, record the answer verbatim with `escalation resolve`. The user's decisions carry.
- **A pass stays closed.** Only failed, changed and new work goes to the next witness. When 6 of 10 pass, fix the other 4 and have those 4 checked; the 6 are never judged again unless something they rest on changes. A patched item that passes its recheck is done. Never ask for a fresh full review because of a patch, and never treat a short summary of a passed item as a thin spot. The engine enforces this for locked items and passed threads.
- **State comes from the tool.** `flow status` for state, `report` for every number, `job show` / `verdict show` for a run; never memory, never a task notification's figure.
- **A refusal names a step: do it. A dead end raises a STEER.** Read a REFUSED worker's or witness's own commands (`job show`, its sidechain) before anything else; never work around the tool.

## Setup (once, in this order)

```
W init --notebook <ID> --question "<one-sentence central question>" --mode <output mode>
# read, in this skill's folder: methodology/SKILL.md (Phase 0; Phase 3, the research journey) and methodology/QUESTION-FRAMEWORKS.md
W loaded --notebook <ID>
~/.local/bin/notebooklm configure --persona "<research-corpus-analyst>" -n <ID>      # before init: the gate denies it after
python3 ~/projects/research-agent/control-plane/scripts/source-audit.py --notebook <ID>   # >= 15 Tier 1-3 sources
EV dump --notebook <ID>
EV init --notebook <ID> --witness-model <opus|sonnet|haiku|fable> --alarm-tokens-phase N --alarm-runs-phase N --alarm-tokens-run N
EV source set-role <sid> subject|excluded --notebook <ID>          # for every CHECK ROLE line init printed, and `excluded` for every CHECK TOPIC source the audit flagged (G6 D6: 28 flagged, none excluded; off-topic sources became threads and each cost a chase round)
EV flow next --notebook <ID>
```
The judging slices (the five checks, the quote-is-the-find rule, the grades, the dispositions, the absence rule, re-read the whole item) reach the workers inside their briefs, where the recorder proves they were read; you read the question methodology.

## Reference and paths

- `reference/OBSERVER-PROTOCOL.md`: the full evidence flow, by section; `flow next` names the section a refusal belongs to. `critical-core.json`: the rule spine, with what enforces each rule.
- Findings: `~/projects/research-agent/library/findings/<topic>/<slug>-YYYY-MM-DD.md` (Write/Edit only, after `flow next` prints the deliverable step; then `EV verify-doc`).
- Notebook index `~/projects/research-agent/observability/notebook-index.json`; registry `observability/evidence/<ID>/evidence-registry.json` (written only by `evidence.py`); witness state `observability/witness-state/<ID>.json`.
- Requires the `notebooklm` skill authenticated (`notebooklm auth check`); the binary is `~/.local/bin/notebooklm`, not on the Bash PATH.
