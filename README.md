<div align="center">

<img src="assets/hero.png" alt="Research Agent 2" />

# Research Agent 2

An experimental fork of [research-agent](https://github.com/Stap0689/research-agent) that checks whether the research method was followed.

</div>

## The problem

A research skill can define a careful method, and the agent can still skip half of it. It reads the method at the
start and drifts from it 40 turns later. One source ends up carrying a conclusion. The session decides it's finished
because it asked enough questions. The report cites sources, so nobody notices.

## How it works

Research runs in Google NotebookLM (now Gemini Notebook). Claude Code directs it, but it doesn't grade its own work.

1. **The session is a dispatcher.** `evidence.py flow next` prints one command. The session runs it, then asks for the
   next one. Its main judgment is what to ask next.
2. **Workers judge the answers.** Each answer goes to a fresh subagent that checks it against the cited passages,
   extracts claims and lists open leads.
3. **Witnesses check the claims.** Separate subagents grade the claims behind each finding against the source text. A
   hook reads their verdicts from the transcript, so the session never types one.
4. **Findings stay locked until the research is complete.** Hooks deny the report until a final critic certifies it
   or you record a decision to stop.

Everything lands in a hash-chained registry for each notebook, and the final report can be checked against it.

You decide the hard cases. When the flow stalls or crosses a spending threshold, it shows you a card with the evidence
and options.

## What's in the repo

| Folder | Contents |
|---|---|
| `research-agent2/` | The skill: a one-page `SKILL.md`, the method, the full protocol and the rule list |
| `notebooklm/` | The NotebookLM skill it depends on, written for notebooklm-py 0.8.7 |
| `engine/` | The Python engine. Standard library only. `evidence.py`, `witness.py` and `source-audit.py` are the entry points |
| `hooks/` | Eight Claude Code hooks |
| `tests/` | Checks that run the hooks and engine in a throwaway home folder |

| Hook | Event | What it does |
|---|---|---|
| `research-qa-gate` | PreToolUse | Blocks questions until scope, persona and source audit are recorded |
| `persona-guard` | PreToolUse | Blocks `configure` calls that would wipe the notebook's persona |
| `witness-gate` | PreToolUse | Makes the evidence flow the only way to question the notebook, and protects its records |
| `completeness-gate` | PreToolUse | Blocks the findings file until the research is certified or you end it |
| `research-persona-observer` | PostToolUse | Records the persona and registers new notebooks |
| `research-import-guard` | PostToolUse | Flags duplicate sources after an import |
| `witness-reinject` | PostToolUse | Puts the current state back in front of the session |
| `research-verdict-recorder` | SubagentStop | Records what workers and witnesses concluded |

## Install

macOS and Linux, or Windows through WSL. See [INSTALL.md](INSTALL.md).

## Use

Start a Claude Code session and ask for the skill by name:

```
/research-agent2 What does the evidence say about retrieval-augmented generation for long documents?
```

- **Don't interrupt a running worker or witness.** Stopping the turn kills the subagent and loses its result.
- **It's expensive.** Every answer is judged by at least one more agent. Use it when being wrong costs more than the
  tokens, and use [research-agent](https://github.com/Stap0689/research-agent) for everyday questions.

## Status

- `witness-gate`, `completeness-gate` and `witness-reinject` were rewritten for this release around the rules in
  `engine/gate_policy.py`. The originals for this version were lost.
- **A pass stays closed.** When a witness passes 6 of 10 topics, the next one judges only the other 4. A passed topic
  goes back to a witness only if something it rests on changes, the sources change, or you reopen the phase. A later witness can still
  propose a topic that's new.
- The tests cover setup, asking, building a worker's brief, the blocks, ending a run, and the recorder saving witness
  verdicts. They use a fake NotebookLM and simulated witnesses.
- They don't cover live workers and witnesses.
- **Very long chats can stop a run.** The flow rereads the notebook's whole chat history at each step, and
  notebooklm-py 0.8.7 refuses a response over 50 MB. One 159-source notebook hit that at a little over 50 questions,
  while an 87-source notebook with 55 questions was fine. Start a new notebook for a second big topic.
- Some limits rest on discipline and aren't enforced. The protocol lists them in section 10.
- Plan, tracker and `T-` numbers in the code point to private build notes that aren't included.

The earlier observer-model version is in the git history, before the evidence-flow release.

## License

MIT
