# Observer Protocol (research-agent2, evidence flow): reference

**Reference, not instruction (plan 0006 D2, 2026-11-06).** The dispatcher's whole instruction is the one-page
`SKILL.md`: run `EV flow next --notebook <ID>`, run what it prints, spawn after a build, repeat. `flow next` names the
section of this file a refusal belongs to (`reference: OBSERVER-PROTOCOL section 2 step 5`); read that section then,
not this file whole. Steps below marked **[the worker brief carries this]** are performed by a worker subagent (ASK,
DISPOSE, REMEDIATE) whose frozen brief quotes the rule verbatim and whose proof of read the recorder checks; the
dispatcher never performs them by hand. Where a printed line from the tool and this text disagree, the printed line is
the authority and the disagreement is a tracker row. "The actor" below is the session before plan 0006; today it is
the dispatcher, and every judgment verb named here that the dispatcher types anyway is counted on the Accountability
Record (`actor-typed judgments`), never blocked.

**Known defects and limits** (do not re-discover them): the rules in section 10 rest on discipline; the Bash gate's
blind spots (a `!` command the user types in the terminal CLI fires no PreToolUse; `reconcile-history` is the
backstop, section 6); witnesses and workers never call notebooklm (they search the corpus dump with `evidence.py
search`); the recorder checks what a witness read, never how it typed the command (plan 0005); the falsification probe
is checked only before phase 3B's judging exit; the brief sizes and the projected 2-3x subagent spend are measured,
alarmed and never capped (plan 0006 R8: `init --alarm-*` seeds); thread coverage (which claims back a thread, COVERED
or BOUNDARY) is a COVER worker's reading, judged by the exit witness (plan 0006 H3, section 5 step 3), and `territory
propose` is a verb `flow next` never prints (typed by hand it is counted as an actor judgment).
Plan, tracker and `T-` numbers in this file point to private build notes that aren't shipped.

The live session (the **actor**) researches per `methodology/SKILL.md`. The answers it will use become atomic
**items** in a canonical evidence registry (claims, findings, leads, territory threads). Independent **witness**
subagents grade those items against the corpus text, and a SubagentStop hook records their verdicts. The actor
never types a verdict, a count or a certificate. Witnesses are spent where the methodology puts the duty: on
findings, on territory backing and on the deliverable, plus one calibration sample per round. Build plans cited below: 0002 (the flow), 0003 (verification at the point of use, the loop
controls), 0004 (STEER, BUDGET_ALARM, fail closed on integrity and never on progress), 0005 (the witness contract verified
by what the transcript shows, the witness model pin, `phase reopen`, the falsification probe) and 0006 (the dispatcher).

`EV` = `python3 ~/projects/research-agent/control-plane/scripts/evidence.py`
`W`  = `python3 ~/projects/research-agent/control-plane/scripts/witness.py`

**Rule zero: state comes from `EV flow status --notebook <ID>`, never from memory.** The reinject hook prints the
gate block after every flow call; after a compaction, run `flow status` before anything else.

**The point of use** is every finding, its supports and againsts, every frozen territory's backing (COVERED
claims, BOUNDARY leads and their absence claims), and the premises of any of these. Everything else you register
is exploration: it may stay unwitnessed, `flow status` and `report` count it, and the deliverable never cites it.

---

## 1. Setup (in this order)

1. `W init --notebook <ID> --question "<one-sentence central question>" --mode <output-mode>`, read the gotchas it prints.
2. Read the methodology from **this skill's folder**: `~/.claude/skills/research-agent2/methodology/SKILL.md` and the
   appendices beside it (that is the path critical-core names; `control-plane/methodology/` has no `SKILL.md`). Then
   `W loaded --notebook <ID>`.
3. Configure the persona (`~/.local/bin/notebooklm configure --persona ... -n <ID>`; the CLI is not on the Bash tool's
   PATH, and the gate matches it by name, full path included) and run the source audit (`source-audit.py`). **Both
   must happen before step 5**: once the registry exists, `configure` is a gated notebooklm call and the gate denies it.
4. `EV dump --notebook <ID>`: the full text of every source, saved under the notebook's evidence directory. It is
   what every quote is cut from and what the witnesses search; keep it after the run (the registry pins it by hash
   and `verify-doc` re-checks the deliverable against it).
5. `EV init --notebook <ID> [--witness-model opus|sonnet|haiku|fable]`: creates the canonical registry and takes the
   server-history baseline (a NotebookLM call; it refuses if the server cannot answer). From here the notebook runs the
   **schema-2 flow** and the rules below apply. ("Schema 2" is the flow's name for "a registry exists"; the registry
   file's own `schema` field reads 1.)
   **The witness model pin** (plan 0005 A5) is set here or never: with `--witness-model <alias>` every witness spawn
   must carry `model: <alias>` exactly and the recorder refuses any other model; without it a witness runs as the plain
   Agent call spawns it. The pin is an Agent-tool alias, the id a witness actually ran on is observed from its sidechain
   and recorded on every verdict (`flow status` prints both: `witness model: pin opus; observed claude-opus-5-5 (3 runs)`).
   The user chooses the pin at the run's open; it cannot be changed afterwards.
6. **Set source roles before the first round.** `init` registers every source as `evidence` and prints a
   `CHECK ROLE` line for any source whose title reads as a subject doc, or the line `no subject-doc candidates` when
   there is none (silence never means the check did not run). For each source that is the subject under study (or must
   be excluded): `EV source set-role <sid> subject|excluded --notebook <ID>`.

## 2. Rounds (Phase 3 Q&A)

1. `EV round open --notebook <ID> --phase <3A|3B|3C|...> --purpose "<what this round is for>"`
2. Ask **only** through `EV ask --notebook <ID> --prompt-file <q.txt>` (or `--question "<q>"`). It runs notebooklm
   itself, stores the raw answer and its citation list under `asks/`, splits it into sentences and counts against the
   round cap (4-5). Never the raw CLI, never `round ask`, never `--new` (it deletes the server conversation the audit
   depends on). It ends with a **grounding line**: how many references locate in the source they name, which name a
   source outside the corpus, and which arXiv ids in the text no source text or title carries. `GROUNDING WEAK` (half
   or fewer locate, or no references at all) means the answer's citations are not usable as they stand: locate every
   claim yourself before importing, or evaluate the answer and ask again with `--cite` (the tool appends an
   instruction to cite every statement). `--require-citations` does that by itself: when an answer comes back with no
   references, the tool registers it and re-asks once with the instruction; the re-ask is its own ask (its source
   names the first as `reask_of`), and **both** need an eval. `EV ask show A<n> --citations` reprints the sentences
   with the passages their markers point at.
   **`--cite` may lead.** It is allowed on a first ask and is the cheaper default for an enumerating prompt (a list, a
   table, "name every X"): on G3 every such first ask without it came back uncited and cost two slots through the
   re-ask, every one with it came back cited at one slot (46/46, 49/49, 16/16). Keep `--require-citations` for a
   question whose uncited answer is still worth reading. An uncited first ask that carried neither prints the hint
   `uncited; next time lead with --cite (one slot) or --require-citations (two slots)`.
   **The disconfirmation probe** (plan 0005 B8): `EV ask --probe falsification ...` tags the ask that applies
   Alexander's Question to the central claim (what would disprove it, and is that evidence in the corpus). The tag is
   in the ask's hash and on its card, so the round's sample witness judges whether the question names a disproof. One
   tagged ask in phase 3B is required before 3B's judging exit (section 5, step 4).
   A failed ask (a timeout, a server error) registers nothing and records the attempt as `X<n>`, which counts against
   the round's ask cap like an ask (`--timeout` is at least 60 s). **The counter shows it**: `flow status` reads
   `asks 4(+1 X)/5`, `round show` lists the attempt under the asks, and the cap refusal prints the arithmetic
   (`4 asks + 1 failed attempt(s) ['X1'] = 5 of 5`). If the server kept the turn anyway, the next reconcile raises
   UNRECORDED_ASK and its card names the attempt, so the user acknowledges it in one prompt. Its answer is never
   evidence; re-ask.
3. **[the worker brief carries this: the ASK worker, `manifest build --ask-job A<n>`, runs the five checks over the
   whole answer with every cited passage located beside it and returns the eval, the misreadings and the thin-spot
   leads; the recorder applies them with `by=worker J<n>` under the same caps.]**
   **Evaluate the answer before the next question** (the methodology's five checks):
   `EV round eval A<n> --notebook <ID> --sufficiency "..." --grounding "..." --thin-spots L3,L4|none
   --contradiction "..."|none --phase-fit 3A`. **No field has a length cap** (plan 0006 J, the user: no self-imposed
   character limits; G6 spent 672,398 tokens on 1-2 character overruns): each check is free text, shown whole on the
   witness card, and the refusal names only a missing check. Thin spots name leads (add them first with `lead add`). The eval enters the
   ask's hash and the round's sample witness reads it; its quality is yours. The next question addresses a failed
   check, not the next item on a list.
   **Write the eval from the whole answer.** `ask` prints every sentence whole when the answer has at most 40
   sentences; past that it prints each cut to 160 characters **and says so** under the list, and `round eval` and
   `lead dispose --ask` repeat that line for such an answer. `ask show A<n>` prints the sentences whole. (G3 actor
   errors a-2 and a-3: two dispositions and one eval were written from a silently truncated print.)
4. **[the worker brief carries this: the same ASK worker reads the draft specs frozen in its manifest, prunes,
   narrows and grades them, and the recorder imports each row through `prepare_claim` and the lint with no override; a
   row the lint refuses is listed on the job and `flow next` prints the `--rejects J<k>` rebuild for every job in ingest
   order, once per job; a rebuild's own re-rejects are counted by `flow status`, never offered again (plan 0006 F2).]**
   **Register what you will use**: claims for what you will carry into a finding, a territory thread, an
   inference's premises, or anything load-bearing.
   **The quote IS the find.** The tool cuts exactly the `find` text out of the source as the claim's quote; nothing
   around it counts. So the find must carry every part of the proposition, not just locate it. For a claim that
   spans two clauses, give both: `"find": ["first clause", "second clause"], "gaps": [{"class": "other"}]` (`claim add
   --find A --find B --gap other`), one gap per pair. You never type quote text.
   Start from the draft: `EV claim draft A<n> --notebook <ID> --out stage-A<n>.json` writes one spec per cited
   sentence and cited source. Its `find` is the window of the source's text that carries most of the sentence's
   words (two windows with a gap when one falls short), looked for in the passage NotebookLM cited and, when that falls
   short, anywhere in the same source (`region: cited|source`); `coverage` is the share of the sentence's content
   words the find carries; the text is the sentence without citation markers or NotebookLM's markdown labels;
   `UNLOCATED` entries list references that name a source outside the corpus or locate nowhere. The summary line says
   how many specs reach the quote bar. A spec under it says more than its find: **narrow the text to what the find
   says**, or widen the find. **The as-drafted yield is a property of the prompt's shape, not of the tool.** Measured:
   on G2, about half of a list-style answer's specs imported as drafted and about one in ten of a synthesis answer's;
   on G3, whose prompts asked for pipe-delimited rows, **0 of 145** specs imported as drafted because every drafted
   text was a whole row carrying the model's own classification fields that no source holds. Since plan 0005 B4 a
   **row-shaped sentence** (two or more `|` with content on each side) drafts one spec per cell that carries three or
   more content words, each with its own find search, and the summary says `row-shaped: R rows -> S specs`; the
   same G3 A2 replays as 25 rows -> 120 cell specs, 68 at the quote bar (G3 drafted 52 row specs, 16 at the bar, 0
   imported as drafted). A cell is still the model's phrasing: read the find before you grade. Prune, correct, then
   `claim import --file <stage.json>` (or `claim add`),
   `finding add`, `lead add`. A stage file is `{"ask": "A<n>", "round": N, "phase": "P", "sid": "<default sid>",
   "claims": [{"kind": "QUOTE|ASSERTION|...", "text": "...", "sid": "...", "find": "<the span>" or ["...", "..."],
   "gaps": [...], "sentences": [k]}]}`; top-level fields default into every claim (not `ask` onto an ABSENCE claim
   with no sentence), and a bare list of claim objects also works. Extra keys (`citations`, `coverage`, `region`,
   `reference`) are ignored.
   **The import lint** refuses, naming the check: `quote-coverage` (under 60% of the text's content words in the
   extracted quotes themselves: the find is an anchor, not the proposition), `content-coverage` (under 30% within
   300 chars of the span: the span is in the wrong place), `scope-words` (a quantifier, modal or count in the text
   that the source does not carry within 300 chars of the span; for an inference, a universal none of its premises
   carries), `premise-overlap` (an inference sharing no word with any premise: a wrong premise id), `absence-note`
   (a note that says "not in corpus", "no source", ... with no logged full-corpus search behind it). Fix the spec, or
   override by name with `"lint_accept": ["quote-coverage"]` in the spec (`claim add --lint-accept`): the override is
   recorded on the claim, enters its hash and is shown on its witness card. A successor whose text still carries a
   word the predecessor's FAIL note quoted gets a `lint:` note, never a refusal. Measured: on G1 the window checks
   catch 9 of the 16 named first-pass FAILs; on G2 `quote-coverage` refuses 24 of the 26 short-span claims and 8% of
   the claims witnesses PASSed. It does not replace the sample.
   **Every `EV search` is logged** as `S<n>` beside a registry. A `claim note`, `claim grade --note` or `lead dispose
   --reason` that claims an absence must cite a full-corpus one with `--searched S<n>` (an ABSENCE claim's own
   `claim absent` record also backs it); a one-source search proves nothing about the corpus.
   **Grade every claim** (`claim grade C<n> G`): no manifest of any role holds a PENDING claim. A sentence with no
   claim is not a fault (`EV ask coverage A<n>` lists them, for information only).
5. **[the worker brief carries this: the DISPOSE worker, `manifest build --dispose-job`, gives every OPEN or carried
   DEFERRED lead of the round its disposition, BOUNDARY through an absence claim with its hits disposed; `flow next`
   prints it when the round is closing or at its cap, and carries DEFERRED and closed-round OPEN leads into the next
   `round open`.]**
   Fan out: every lead gets a disposition, each with its own flags:
   - `lead dispose L<n> --disposition CHASED --to-round N --ask A<n>` (the round and the ask of that round that
     chased it; the ask must exist and belong to round N) **or** `--to-round N --claims C<a>,C<b>` (active claims
     registered in round N: the form a claims-only chase round uses, plan 0005 B1). Exactly one of the two. The lead
     card shows which form chased it. A CHASED lead whose text shares no content word with the named answer or
     claims gets the note `disposition-overlap` on its disposition and card (never a refusal: G3 L9 was disposed
     CHASED by an ask whose answer never touched it);
   - `--disposition BOUNDED --cap "<the bound, free text>"`;
   - `--disposition BOUNDARY --claim C<n>` (an ABSENCE claim with its `claim absent` record);
   - `--disposition DEFERRED --to-round N` (the round that will chase it; carry it with `round open --carry L<n>`; a
     carried lead no ask of the round reached may be DEFERRED again, to a later round, with a reason: that is this
     round's disposition and the receiving round carries it again, plan 0006 F1);
   - `--disposition OUT-OF-SCOPE --reason "..."`.
   (`--round` is the older spelling of `--to-round`.)
   `--cap` and `--reason` are accepted with any disposition and enter the hash; a reason that claims an absence needs
   `--searched S<n>`. **A DEFERRED lead the round's sample PASSed is locked.** Chasing it (`--disposition CHASED`,
   in either form, in the open round) needs no `--unlock`: the unlock is recorded as `deferred-chased` and the CHASED
   disposition goes before a witness again. Deferring it again to a later round, when the open round carries it, needs
   none either: the unlock is recorded as `deferred-redeferred` and the new DEFERRED goes before a witness again (plan
   0006 J, A-7; G6 D8: every text said "defer it again" while only CHASED released the lock). Any other change to a
   locked lead needs `--unlock`. (G3 rows 11-12: with
   only the `--ask` form, a lead chased by a claims-only round could not be disposed CHASED and the no-unlock path was
   unreachable; the `--claims` form closes both.)
6. `EV round close --notebook <ID>`. It refuses while an ask has no eval, a lead is undisposed, or a carried DEFERRED
   lead still holds the disposition it arrived with (a DEFERRED the round wrote, to a later round, counts as disposed;
   plan 0006 F1, G5 E-6). A round with no ask closes when it holds a claim of its own (a chase round
   that registers corpus claims for a frozen thread); a round with neither is refused. It also runs
   `reconcile-history` (section 6). `round show` lists what is missing.
7. **Build the round's sample before the next round opens** (section 3). `round open` and `phase exit-request`
   refuse while a closed round has no witness build; the sample's verdict may still be outstanding.

## 3. Witnesses

**When to build:**
- **After each round closes:** `EV manifest build --notebook <ID> --round <N>` builds the round's **calibration
  sample**: one shard of at most 30 items (the asks first, then claims and leads stratified by kind and grade,
  point-of-use items and inferences first), drawn with a seed that belongs to the round (a voided sample rebuilds
  to the same items; `flow status` shows the seed). The sample is **non-blocking for research**: open the next round
  and keep asking while its witness runs. It does block an exit: `phase exit-request` waits until every outstanding
  manifest, the sample included, has its verdict. It is not optional: no later round and no exit until it is built. One sample per
  round, before any full build. `--round <N> --full` judges the rest of the round; `report` prints a hint to use it
  when a sample's first-pass FAIL rate is above 20%.
- **After `finding add` / `finding link`**, once no round or remediation is open: `EV manifest build --finding F<n>`
  (or `--findings` for every active finding). The scope is the finding with its unlocked supports, againsts and
  their premises, in one shard, whatever phase those claims belong to. A load-bearing finding needs two
  independent PASSes (build it again). A finding PASSed while something it rests on FAILs stays unlocked; judge it
  again once the remediation closes.
- **Exits** (section 5), **remediation and tiebreaks** (section 4), **the CRITIC** (section 8).

1. Each build prints one manifest per shard (about 30 items each), its 3-line prompt (`EV manifest prompt <sha>`
   reprints it) and, under the prompt, the **spawn line**: `model: <pin>` when `init` pinned a witness model, or
   `spawn: plain Agent call (no model, effort or isolation)`:
   ```
   RA2-WITNESS v1 notebook=<uuid> manifest=<sha12> nonce=<hex> role=<ROLE>
   Run: python3 ~/projects/research-agent/control-plane/scripts/evidence.py brief --manifest <sha12>
   Follow it exactly. Your final message must be only the verdict JSON it specifies.
   ```
   **The brief is frozen at build** (plan 0005 A1): `manifest build` and `phase exit-request` render every shard's
   brief once, cut it into pages of at most 18,000 characters (20,000 UTF-8 bytes, under Claude Code's Bash result
   cap), and store the pages' hashes on the manifest record. Every page, a one-page brief included, opens with
   `RA2-BRIEF-PAGE k of N manifest <sha12>` and closes with `RA2-BRIEF-END k of N manifest <sha12> body <hash>`; a
   non-final page ends by naming the command for the next (`brief --manifest <sha12> --page k`). A brief whose page 1
   is still over the cap comes back to the witness as Claude Code's `<persisted-output>` preview naming a saved file;
   reading that file back with the Read tool, whole or in offset chunks, counts (plan 0005 §5: every G3 witness but one
   read its brief that way). A piped or paged read is fine when every page's marker pair lands with its hash intact.
2. Spawn **exactly one Explore subagent per shard** with that prompt verbatim: no added context, no summary of
   your work, **and no `model`, `effort` or `isolation` on the Agent call** unless `flow status` prints a witness
   model pin, in which case the call carries `model: <pin>` exactly and nothing else (G3 row 10: the recorder refused
   a spawn with a model the protocol had not mentioned, 104,569 tokens). The witness types the manifest sha itself:
   a brief run as `--manifest "$M"` (the sha in a shell variable) is reported `brief: absent`, because the command text
   is what names the manifest the pages belong to.
3. Wait for the worker's or witness's stop. The recorder's `systemMessage` may not surface in the dispatcher's context
   for a background spawn (G6: none did); read the result from `flow status` or `flow next`. The recorder checks the
   prompt, the agent type, the spawn against the pin, and
   **the proof of read** (plan 0005 A2): every frozen page's marker pair, hash intact, in the output of a command that
   ran `evidence.py brief --manifest <sha12>` (or in the persisted file that command's result named, read back with
   Read), and an `RA2-RECHECK ... result=CLEAN` line in the output of a command that ran `recheck --manifest <sha12>`.
   **How the witness spelled the command is not checked**: a relative path, `-I`, `2>&1`, `; echo`, a `head` that
   leaves the pages whole, a prose preamble or a code fence around the verdict JSON are all fine. Then it ingests the
   verdict. It names how the witness stopped:
   - **VERDICT**: its verdict JSON is judged.
   - **REFUSED (PROCEDURAL)**: it stopped early, answered prose with no JSON object, a page is missing or altered, the
     recheck is missing or not CLEAN, or the spawn carried a model off the pin (Step 0 applies to an EXIT or CRITIC
     manifest with no item too). It judged nothing. **The refusal names what the transcript showed**, finding first:
     `brief: pages seen [1, 3] of 3, missing [2]; 2 invocation(s): <the commands>`, `persisted by Claude Code (72.7KB),
     read back through Read: 75,953 chars`, `recheck: '<line>': the scope changed since the manifest was built`,
     `the witness was spawned with model: sonnet; this run pins the witness model to opus`. **Read it, and the refused
     witness's own commands (its sidechain under `~/.claude/projects/.../subagents/`), before you do anything else;
     reading them is expected.** The first refusal in a row on a scope costs no exit FAIL and no in-round cycle; a
     second in a row costs both (the shards of one build are one attempt: a sibling shard refused on the same cause
     is not the repeat, the next build's refusal is; `flow next` counts the same way, plan 0006 K, and a `continue`
     you record on its STEER restarts the count). Rebuild the manifest and spawn a fresh witness. **Dead-end bar
     for repeated refusals** (G3 row 8): a second refusal is a dead end only when it is identical to the first and
     names a cause the witness's transcript does not explain (the pages are all there and hash intact, the recheck line
     is CLEAN, the spawn matches, and the recorder still refuses). A refusal the transcript explains (a page the
     witness never ran, a `head` that cut a footer, a model on the spawn) is procedural: fix the cause and respawn, no
     STEER. Two refused runs in one phase raise the BUDGET_ALARM `refused:P` card (section 7); it prompts and refuses
     nothing.
   - **INFRA_STOP**: the infrastructure killed it (its last record is Claude Code's API error for a budget cap, a rate
     limit, an overload or a lost connection; a model content refusal is PROCEDURAL). No verdict is recorded and the
     manifest stays OUTSTANDING: spawn a fresh witness with the same prompt (`EV manifest prompt <sha>`). A death after
     the witness's `brief` counts as a run for the budget alarm, a manifest whose witness died while judging is never
     voided, and a **second death on one manifest raises a STEER**: ask the user before the next retry.
   The earliest witness on a manifest is its verdict; a second one is refused, except over an earlier one recorded as
   dead (an INFRA_STOP whose own stop was never recorded is detected once its transcript has been quiet 5 minutes). An
   earlier witness whose transcript is refused as a witness (a symlink, an agent definition named Explore, not a
   sidechain) blocks the manifest outright: that is an integrity problem for the user, never a release.
4. **PASSed items lock, and a pass stays closed.** A locked, unchanged item never enters a later scope. A later witness
   sees it only as shortened context, so a thin or vague summary of it is no fault. A dispute reopens the question (a
   LOCK_DISPUTE card) only when the corpus contradicts the item, with evidence: FALSE-ABSENT, FALSE-PRESENT,
   SPAN-NOT-SUPPORTING, MISATTRIBUTED, SPLICE, NEEDLE-INADEQUATE, HIT-MISDISPOSED, INDEPENDENCE-WRONG or
   DISPOSITION-UNSUPPORTED. Any other FAIL on it is logged and the pass stands.
5. **An item in an outstanding manifest is frozen** until its verdict: `claim grade`, `claim retire`, `finding link`,
   `lead dispose`, `round eval` on it refuse (an edit under a running witness would come back STALE and escape
   every later scope). Notes and `claim affirm` move no hash and stay allowed. Only an escalation decision moves a
   frozen item.
6. A manifest built on a wrong scope (a failed import, a stale set) is voided before any witness runs on it:
   `EV manifest void <sha> --reason "..."`. Once a witness transcript exists the manifest is ingested, never voided.

## 4. Remediation (disk-only; research continues)

A FAIL opens a remediation. Asks and new rounds continue; phase exits, FINDING builds and the CRITIC wait until it
closes.
**[the worker brief carries this: the REMEDIATE worker, `manifest build --remediate-job`, re-reads every FAILED item
WHOLE (the G4 second FAILs came from fixing only the named fault), lists every defect, and returns one fix per item
(regrade, split, retire, retire-successor, re-eval, re-dispose) or a contest; the recorder applies the fix through the
store's verbs with `by=worker J<n>`, and `flow next` then prints `--remediate [--contest ...]` for the witness. Findings
stay the actor's (`finding edit`, Q6).]**
1. Fix only the FAILed items: `claim grade`, `claim split` (a COMPOUND claim), `claim retire` with a successor
   (`claim add ... --successor-of C<n>`), `finding link`, `lead retire L<n> --successor L<m>` (or `lead add
   --successor-of L<n>`), `round eval A<n>` for a FAILed ask. A FAILed finding: `finding edit F<n> --text "..."`
   (retires it and adds its successor over the same supports, in one write), or `finding retire F<n> --reason "..."
   [--successor F<m>]` (an existing finding carries the corrected text; a locked successor keeps its lock). The retired
   finding leaves the point of use; its FAIL settles once the successor locks.
2. `EV manifest build --notebook <ID> --remediate`: every FAILED item across verdicts plus its successors, one
   build per round (`--remediate V<n>` takes one verdict). A retired FAILed item is never scoped; it settles once
   its successors lock. `--contest C<n>` puts a FAILed item before a fresh witness unchanged when you believe the
   FAIL is wrong.
3. Spawn the witness as in section 3. Repeat until the remediation closes. The witness checks the patch: the named fault
   is fixed, and the fix added no new error. A point the earlier witness did not raise goes in its note, unless the
   corpus contradicts the item.

**CONTESTED.** A FAIL in a ROUND, FINDING or EXIT scope on content and grade a witness PASSed before opens no
remediation: the item is CONTESTED (`flow status` lists it). `EV manifest build --tiebreak` scopes every contested
item for one tiebreak witness that sees both verdicts; its verdict is final (PASS locks, FAIL remediates). An item
you edit or retire meanwhile is moot and returns to the normal scopes.

**Premises.** Regrading a premise does not unlock its inferences: each is flagged `premise_moved` (on its card
and in `flow status`). Answer the flag with `claim affirm C<n>` (the grade still holds) or a regrade. A judging
exit and the CRITIC refuse while a flagged claim is at the point of use. Retiring a premise resets its inferences
to PENDING: regrade them or `claim repremise C<n> --from C<a> --to C<b>`.

**Ceilings.** A lineage FAILed by two remediation witnesses (successors count with their predecessors) raises
ITEM_STALL. A round whose third in-round cycle still FAILs raises ROUND_STALL: remediation builds, tiebreaks and
any full build after the round's first count as cycles; the sample and the first full build do not.
`cycle-record --round <N>` renders the round's record (section 7).

## 5. Phase exit and territory

1. `EV phase exit-request --notebook <ID> --phase <P>` reconciles the server history (section 6), builds the EXIT
   manifest(s) and prints their prompts.
2. **The first exit witness MAPS** the phase's territory from the corpus (threads with locating substance); its
   scope holds no item. Its brief shows what earlier phases froze (ALREADY MAPPED, with each thread's backing): it
   maps the ground this phase's question adds and does not re-map an earlier phase's threads (plan 0006 K, G7 pause
   4: 3B re-drew 3A's ground). Its map freezes as version 1 with **every thread OPEN** (a status the witness suggests is
   kept only as a hint). An empty map is not clean. **A mapping exit never closes the phase**, however clean it is.
3. **Cover, then chase** (plan 0006 H3, user decision 2026-11-06) **[the worker brief carries this]**. After the mapping
   exit, and again after every chase round closes, `flow next` prints `manifest build --cover-job <P>`. A COVER worker
   reads every graded claim of the research so far, from every phase, and every BOUNDARY-disposed lead, and backs each
   thread it can (a claim from an earlier phase backs a thread like any other; the closed-phase guard does not apply to
   a COVER scope, plan 0006 K): COVERED with
   the active claims that cover the thread's substance (never an ABSENCE claim), BOUNDARY with a BOUNDARY-disposed lead
   whose ABSENCE claim bounds it, or OPEN with a why naming which part of the substance no claim carries. The bar is
   the thread's frozen substance, never every corpus source that touches the thread; the brief shows what earlier
   passes said so the bar does not move between passes (plan 0006 J, G6 I-7). A chase round is for what COVER leaves
   OPEN. `flow next` prints `round open --phase <P> --purpose "chase: <thread>"` for those only; a chase round runs
   asks aimed at the thread (the round cap applies) and may also register claims from the corpus with no ask, closing
   once it holds one (G6 wrong-line #5: every chase round ran asks). COVER runs again once it closes. A thread still
   OPEN after two chase rounds is a STEER card. The backings are written as one territory version with the job's `by`;
   `territory show --phase <P>` lists them. `territory propose` (the same backing rules, by hand) is never printed.
   `phase exit-request` refuses while any thread is OPEN, unbacked, or backed by an item that has since been
   retired or re-disposed, while a closed round of the phase has no witness build, and while a claim at the point
   of use carries an unanswered `premise_moved` flag.
   `territory show --phase <P>` lists what is still to chase.
4. **Later exit witnesses JUDGE** the backed threads. A FAIL on a COVERED thread reopens it (plan 0006 K, K-8): the
   thread goes back to OPEN with the failed backing kept on it (`failed_backing`: the claims, the verdict, reason and
   note), the exit refuses until it is re-backed, `flow next` row 16 offers it to COVER with the FAIL shown, and the
   recorder refuses re-backing it with the identical set. A FAIL on a BOUNDARY thread is a BOUNDARY_DISPUTE card. Their
   scope is the threads' unlocked backing, from any phase
   (COVERED claims, BOUNDARY leads and their absence claims, and those claims' premises); locked backing is shown
   as context. A thread passes only if its backing passes: COVERED when the named claims carry what the corpus says
   on the thread, BOUNDARY when the corpus says nothing past the absence claim (a FAIL on it is a BOUNDARY_DISPUTE).
   **Passed threads stay closed.** A thread an earlier exit witness PASSed is not judged again while its substance,
   backing, backing items and the corpus are unchanged and the items are locked. The brief lists it as CLOSED, and a FAIL
   on it is logged without effect; a corpus contradiction goes to the user as a lock dispute on its backing item. A
   changed backing, a new or changed source, a later FAIL or `phase reopen` puts it back before a witness.
   **Phase 3B's judging exit also needs a falsification probe** (plan 0005 B8): `phase exit-request --phase 3B` is
   refused while no ask of 3B is tagged `--probe falsification` (section 2, step 2), and the refusal names the step.
   A run that skips 3B is not checked; apply Alexander's Question in 3A then and say so in the findings.
5. A locating thread the witness proposes makes the exit FAIL; accept proposals with
   `territory propose --phase <P> --from-verdict V<n>` (they enter OPEN), chase and back them, request the exit again.
6. A clean judging exit closes the phase. Two consecutive exit FAILs raise EXIT_STALL (section 7); a failed mapping
   exit counts toward it, a clean one resets it. `cycle-record --phase <P>` renders what the user sees. **Judges
   disagree on thread coverage often enough to decide a closure** (G3: two exit witnesses FAILed the same two threads
   and were refused on transport; the third passed everything and closed 3A). The Accountability Record prints every
   exit attempt per phase with each witness's verdict or refusal and marks a closure `single judge after N attempts`,
   so a lenient single judge is visible on the deliverable; a second judge is not required.
7. **`EV phase reopen --phase <P> --reason "..."`** (plan 0005 A7) puts a cleanly exited or decision-closed phase back
   to OPEN: when the user decides a thread was closed thin, when a later phase shows a 3A thread needs more backing,
   or when a closure rested on a single judge you no longer trust. It is refused while the flow is terminated, the
   phase is not CLOSED, a manifest of the phase is outstanding or an escalation is open. Nothing is deleted: the exit
   verdicts and the exit-FAIL streak stay, the territory keeps its version (the next judging exit re-judges it), the
   closure it undid is kept on the record, and the CRITIC certificate is voided. `phase status` prints the reopen
   history; `territory propose` on a CLOSED phase is refused (reopen first). (G3 row 14: the user's decision to
   strengthen 3A was not executable because no verb reopened it.)

## 6. Out-of-band asks: reconcile-history

`round open`, `round close`, `manifest build` and `phase exit-request` compare the server's conversation history
with the registry in both directions (`EV reconcile-history --notebook <ID>` runs it on demand). A server turn the registry never
recorded, or a registered ask with no server turn, raises **UNRECORDED_ASK**. Paste its card and ask the user
(section 7); the options are `acknowledge` or `retire-claims`. An acknowledgement holds the turn by its number and
question, so a turn whose answer the server fills in later stays acknowledged. A turn left by your own failed
`EV ask` still raises the card (a failed attempt never vouches for a turn by itself: pyreview Phase B showed a forced
failure could hide an out-of-band ask); the card names the matching attempt `X<n>` (section 2) with its time and
error, and an attempt names at most one turn, once. Its answer never becomes an ask.

This is the backstop for what the Bash gate cannot see:
- a script file run by path;
- a symlink or copy of the CLI under another name;
- a command word assembled from variables that never spells the CLI;
- a non-shell runner (`ssh host ...`, `screen`);
- **a command the user types directly.** Measured 2026-10-27 (T-0002-a-16): in the terminal CLI a `!` command runs
  in a shell **without firing PreToolUse**; in the VSCode extension a `!` message is a chat prompt and nothing runs.

## 7. Escalations (the user decides)

**The rule (user decision, 2026-10-30): fail closed on integrity, never on progress.** Integrity refusals (a typed
verdict, citing an unlocked item, editing an item under a running witness, an unrecorded ask) never move. A
procedural refusal names the step to do; do it. A **dead end** (a valid corrected state exists and no verb reaches
it) is a STEER card, never a reason to stop or to work around the tool.

**Which one you are looking at.** A refusal that names a step to do (eval the ask, dispose the lead, wait for the
outstanding manifest) is procedural: do the step, no card. A refusal that names a rule (locked, frozen, unlocked at
the point of use, not the canonical registry) is integrity: no option moves it; fix the thing it names. `REFUSED
(dead end)` is the tool telling you it raised a STEER. If none fits and you are still blocked, raise a STEER
yourself; never stop the run or reach around the tool. Nothing in the flow ends a run on spend or on a counter:
the loop counters (EXIT_STALL, ITEM_STALL, ROUND_STALL) and BUDGET_ALARM pause and show the user the record, and
every one of them offers `continue`.

Kinds: LOCK_DISPUTE, EXIT_STALL, BOUNDARY_DISPUTE, ITEM_STALL, ROUND_STALL, UNRECORDED_ASK, BUDGET_ALARM, and:
- **STEER** (plan 0004): a dead end. The tool raises it itself when a refusal is one (the command prints `REFUSED
  (dead end)`, then the card; exit 3). You raise it when you are stuck in a way the procedure does not name:
  `escalation raise --kind STEER --note "<what is blocked and why>" [--blocked "<the refused command>"] [--phase P]
  [--correction drop-remediation --item ID ... | --correction release-witness --manifest SHA12 --agent ID |
  --correction finding-retire --item F<n> [--successor F<m>]]`. The tool validates a correction against its own
  dead-end predicate and refuses one that is not: `drop-remediation` only items no build can scope, `release-witness`
  only an earlier witness whose records cannot be read (quiet 5 minutes) or that died on an infrastructure error,
  `finding-retire` only a FAILed finding no running witness holds. `accept-correction` waits until every other card is
  resolved. A STEER does not pause the recorder: witnesses still running are ingested. Options: `accept-correction` (apply the recorded correction through
  the store's verbs and continue; offered only when one is recorded), `continue` (lift the pause, change nothing),
  `close-by-decision` (only with a phase), `terminate`.
- **BUDGET_ALARM** (plan 0004): a witness spend threshold crossed (runs or subagent tokens per phase, or tokens for
  the run; thresholds in `evidence_flow_state.py`), or **a yield threshold** (plan 0005 A4): `refused:P` raises at a
  phase's second refused witness run, and the card lists every refusal's reason, so six refusals no longer pass in
  silence under the spend bar (G3 raised no card until run 9). It is a prompt to approve the spend, **never a
  ceiling**: nothing is refused on spend or on refusals, and a witness already running is still ingested while the
  card is open. `continue` moves each crossed threshold to the current value plus one step; `close-by-decision` (with
  a phase) and `terminate` steer.
- CLOSE_BY_DECISION closes one phase without a clean exit: `escalation raise --kind CLOSE_BY_DECISION --phase <P> --note "..."`.
- TERMINATE ends the whole flow: `escalation raise --kind TERMINATE --note "..."` (no `--phase`). It needs no round
  and no ask. It is refused while another escalation is open or while an open round holds an ask (close that
  round first); an open round with no ask is abandoned.

While one is open, asks and mutations are refused.
1. `EV escalation show <E>` and **paste the card into your visible reply** before AskUserQuestion, with your
   evidence and recommendation. The user cannot see your thinking. Every open card ends with **the effect of each
   option**, computed on a copy of the registry (remediation left, point of use unlocked, open phases, whether the
   CRITIC would build). Recommend the option whose effect clears the block in one decision.
   **Converging or stuck, first** (plan 0006 J, C-1; the user at G6 E3). A BUDGET_ALARM or STEER reply opens with the
   verdict, read from the card's `trajectory` lines (the tool prints them; never assemble them by hand):
   - *trajectory*: is the count of open work falling (OPEN threads per COVER pass, leads left to dispose)? Flat or
     rising across passes means stuck.
   - *did each recent step close what it targeted?* A chase that closes its thread at the next COVER is converging;
     steps that keep producing work without closing their target are stuck.
   - *the cap and the bound*: name the built-in cap (a thread OPEN after two chases is a STEER) and the worst case it
     implies (the card's "at most N more chase rounds"), then what is bounded (the rest of the loop) and what is not
     (an exit witness never yet run, a phase not started).
   - *overhead that inflates cost without blocking convergence*, named separately (respawns, a worker fault class).
   - *attribution and projection*: where the tokens went by role (the card's per-phase table), what each further step
     costs, labelled as a projection.
   - *a staged stop point*: recommend the next measurable milestone ("continue to the 3A judging exit, then reassess
     before 3B"), and say what stopping now loses.
   Stuck looks like: the same item reopened by successive judges, a fix the tool refuses, a mismatch no chase can
   repair. That is a STEER with a named dead end, never a `continue`. "`continue` because it is the only option the
   tool applies" is not grounding (G6 E3 took three prompts on it).
2. Ask with the card's closed option list (ROUND_STALL: `retire-remaining` retires what is still FAILED in the
   round; `continue` resets the round's counter).
3. `EV escalation resolve <E> --decision <option> --answer "<the user's answer, verbatim>"`. The decision carries
   and is never re-asked.
4. A closing decision is spent by `phase close --by-decision <E>`. A phase reopened after it (`phase reopen`, section
   5 step 7, or a lock release inside it) needs a new decision.
5. A recorded `terminate` applies on resolve: every open phase closes by that decision, outstanding manifests are
   voided, and the flow is terminated. A `continue` lifts the pause and ends nothing.
6. **Named gaps** (every close by decision, and each phase TERMINATE closes) list the threads still to chase, the
   locating proposals, the remediation items, the items at the point of use no witness locked (`never witnessed
   (point of use)`), and how many exploration items no witness judged. The card shows them before the user decides.

## 8. Completeness and the deliverable

1. When every phase is closed and nothing is open (round, remediation, CONTESTED item, manifest), `flow next` prints
   **`manifest build --findings-job`** (plan 0006 K, K-10): a FINDINGS worker reads every graded claim of every phase,
   the territories and the existing findings, and returns the findings the deliverable rests on (text, kind, supports,
   against, load_bearing, cap); the recorder adds each through `finding add` with `by` set to the job, so no finding is
   ever typed by the dispatcher. A pass is owed whenever the claims changed since the last one. Then, for every finding
   with an unlocked item at its point of use, `manifest build --finding F<n>` (the FINDING witness), until every item
   at the point of use is locked (items a decision closure carries as named gaps excepted) with no unanswered
   `premise_moved` flag among them: `EV manifest build --notebook <ID> --critic`, then spawn the witness as in
   section 3. The CRITIC brief lists the unwitnessed exploration items by id.
   **A CRITIC vein has a route** (K-9): each locating vein is recorded as a proposal on the territory of the phase it
   names (else the central phase); `flow next` prints `phase reopen --phase <P> --reason ...`, then `territory propose
   --phase <P> --from-verdict V<n>` (the vein becomes an OPEN thread), then COVER, a chase round if needed, the judging
   exit, the close, a FINDINGS pass over the new claims, and the CRITIC again. The same `territory propose
   --from-verdict` step now routes a judging exit's locating proposals.
2. A CLEAN CRITIC verdict, ingested by the recorder, certifies completeness. Any later edit, unlock or reopened
   phase (`phase reopen`, or a lock release inside a closed phase) voids it.
3. The only other ways to end are the user's recorded decisions: `close-terminal` (an EXIT_STALL or
   CLOSE_BY_DECISION option) or `terminate` (a TERMINATE escalation, section 7). There is no flag and no override.
   A standing CRITIC certificate also ends the flow for the machine-wide gate (section 9): the gate stops treating
   the notebook as active until an edit voids the certificate.
4. `completeness-gate.py` denies the findings write (`library/findings/**.md`) until one of the two stands. It reads
   every notebook id in the text; a deliverable naming no id is denied while a flow is active.
5. Write the deliverable with the Write/Edit tools (a shell write to a findings file is denied). Cite findings as
   `**F<n>.**` (the rendered deliverable's head) or `[F<n>]`; **every `F<n>` token in the document outside the
   Accountability Record is read as a citation** and must name a locked finding (write "F-one score", never "F1
   score"), and an unlocked finding's text in the document fails too. Append the **Accountability Record** block `EV report --notebook <ID>` prints,
   line for line (it carries the witness runs and subagent tokens by role and round, each round's first-pass FAIL
   rate, the locked-then-failed items and the lineages, all computed from the registry: the verdict stores the cost
   its own transcript shows, the figure Claude Code's task notification reports); `verify-doc` recomputes the block
   and fails the document when it is missing or any line differs.
   Then `EV verify-doc <findings.md> --notebook <ID>`: every quoted fragment must be a registered, tool-extracted
   quote of a witnessed (locked) claim.

## 9. When the gate denies a command

While a schema-2 flow is active (registry written in the last 12 h, not terminated, no standing CRITIC
certificate), witness-gate denies anything it cannot read
or that could reach notebooklm unrecorded. Rephrase rather than work around it:
- Plain commands. Long, deeply nested or heavily quoted commands are opaque and denied.
- Every notebooklm call names its notebook explicitly with `-n <ID>`.
- Never set or mention `RA_EVIDENCE_DIR`, `RESEARCH_AGENT_HOME`, `WITNESS_STATE_DIR`, `RA_NOTEBOOKLM_CLI`,
  `RA2_ANCHOR_DIR`, a gate override, or the hooks' state directory.
- No `--corpus` on an evidence CLI; use `--notebook <ID>`.
- No shell writes to a findings file.
- Known false positive: even a `grep` for the literal CLI name in an unusual spelling can be denied while a flow
  is active. Put such text in a file and run it by path.
- `EV --help` and `EV <verb> --help` pass with no `--notebook` (a help request is not an ask; G3 row 3).
Subagents run only the read verbs (brief, recheck, search, locate, the show/status views).
The anchor directory is denied to you; `EV flow status --notebook <ID>` prints the head and verdict anchors and
whether the registry extends them.

**What G2's fresh reader got wrong** (plan 0004 B6; each is stated where it applies):
- the methodology path is the skill's own `methodology/` folder (section 1, step 2);
- the CLI is `~/.local/bin/notebooklm`, not on the PATH (section 1, step 3);
- "schema 2" names the flow, not the registry file's `schema` field (section 1, step 5);
- no eval field, disposition text, why, note or label has a length cap; every one is shown whole (section 2, step 3; plan 0006 J);
- **the quote IS the find**: a find that only locates the span backs only itself (section 2, step 4);
- each disposition has its own flags (section 2, step 5);
- a sampled DEFERRED lead is locked, and chasing it needs no `--unlock` (section 2, step 5);
- an exit request waits for every outstanding manifest, the round's sample included (section 3);
- a chase round may close with claims and no ask (section 2, step 6).

**What G3's fresh reader got wrong** (plan 0005 B7, tracker 0014 wrong-protocol-lines 1-15; each is stated where it
applies, and the tool was changed where the tool was wrong):
- the ask counter shows failed attempts and the cap refusal prints the arithmetic (1; section 2, step 2);
- `--cite` may lead and is the cheaper default for an enumerating prompt (2; section 2, step 2);
- `EV ask --help` passes the gate (3; section 9);
- the as-drafted yield is a property of prompt shape; a row-shaped answer drafts one spec per cell (4; section 2, step 4);
- an eval refusal prints the length and the overage (5; section 2, step 3);
- `init` prints `no subject-doc candidates` when the list is empty (6; section 1, step 6);
- the recorder checks what the witness read, never how it typed the command (7, 13; section 3, steps 1 and 3);
- read a refusal and the refused witness's own commands before any STEER; the dead-end bar (8; section 3, step 3);
- a prose preamble or a fence around the verdict JSON is fine (9; section 3, step 3);
- no `model`, `effort` or `isolation` on the spawn unless a pin is printed, then `model: <pin>` exactly (10; section 3, step 2);
- CHASED takes `--ask` or `--claims`, so a chase round can record CHASED and `deferred-chased` is reachable (11, 12; section 2, step 5);
- `phase reopen` exists and voids what section 8 says it voids (14; section 5, step 7);
- judges disagree on thread coverage; every exit attempt is on the record (15; section 5, step 6).

## 10. Not mechanically enforced

Stated plainly, so nobody mistakes them for checked rules. They remain the actor's discipline (critical-core marks them):
- **Actor-typed judgments are counted, not blocked** (plan 0006 R6). Every judgment verb (`round eval`, `claim grade`,
  `claim import`, `lead dispose`, `claim retire`, ...) still runs for the dispatcher; `flow next` never prints one, and
  `report` counts each event with no worker or decision provenance as an actor-typed judgment (the G5 target is 0).
  Nothing denies them: a denial would be a new dead end when a worker kind fails twice.
- **methodology-loaded** on a schema-2 notebook: `flow next` prints `W loaded` first while the state says not read,
  but the ask path does not check it; the judging slices reach the workers by proof of read, the question methodology
  rests on the dispatcher.
- **no-context-in-exploration**: no check on 3A question framing (the dispatcher authors every question).
- **The quality of an eval** (bidirectional-eval): the ASK worker writes it from the whole answer and the sample
  witness reads it, but nothing checks that the next question answers a failed check; `flow next` prints the failed
  checks and thin spots under the ask command, the question is the dispatcher's.
- **Thread coverage**: which claims cover a thread, and COVERED against BOUNDARY, is the COVER worker's reading (row 16,
  section 5 step 3), judged by the exit witness; the recorder checks the backing's form (scoped, active, non-ABSENCE
  claims; a BOUNDARY lead with its absence claim), never whether the claims carry the thread.
- **falsification**: partly. Phase 3B's judging exit needs one ask tagged `--probe falsification` (section 5, step
  4) and the sample witness sees the tag on its card; whether the question really names what would disprove the
  central claim, and the whole rule when a run skips 3B, rest on the actor.
- **competing-hypotheses**: findings carry `against`, but nothing requires an alternative.
- **Thread coverage rests on the judge, and judges vary** (G3 row 15): the record shows every exit attempt and marks
  a closure by a single judge after refused or FAILed attempts, but nothing requires a second judge. Reading that
  line before you trust a closure, and reopening the phase when you do not, rest on you.
- **The witness model pin is an alias**: the recorder checks that every observed id is of the pin's family
  (`claude-<pin>-...`); which id the alias resolves to on a given key is observed, never chosen.
- **gaps-surfaced**: no check on the deliverable's gaps section.
- **spec-coverage / conclusion-dependencies**: the CRITIC brief does not carry the central question or a
  dependency-attack instruction, so these rest on the actor and the CRITIC's own reading.
- **Unwitnessed exploration**: a wrong claim nothing cites is never witnessed and can still steer your questions.
  The sample measures the rate; the deliverable cannot cite such a claim. The import lint catches the text-detectable
  part (G1: 9 of 16 named FAILs, 7 of 25 span FAILs; G2: 24 of 26 short spans); a paraphrase that keeps the quote's
  words and quietly drops a qualifier passes it.
- **A drafted find from elsewhere in the source** (`region: source`) is chosen by word overlap, not meaning: it can
  sit in a related-work paragraph about another paper. The actor's grade and the witness judge it; the draft does not.
- **The auto re-ask runs before the first answer's eval**: `--require-citations` is the one place the tool asks again
  without an eval in between. Both asks still need one before the round closes; that the uncited answer was weighed
  rests on the actor.
- **A failed ask's server answer** (`X<n>`) is never registered, so nothing can cite it, but `notebooklm history` is
  a read verb the gate allows: reading that answer and using it as knowledge rests on the actor. The card names the
  attempt; whether the turn really came from that failed call is the user's judgment on the card.
- **Lint refusals are not counted**: a refused import writes nothing, so only the overrides (`lint_accept` on a claim)
  are in the registry; the refusals live in the session transcript.
- **`--searched` relevance is not checked**: the lint accepts any logged full-corpus search behind an absence note or
  disposition reason; a lead card shows what the cited search actually searched, and the witness judges whether it
  backs the reason. Notes never reach a card.
- **Three Phase C fields sit outside every hash**: the `lint_accept` detail text on a card (the check names are hashed),
  an ask's `references` and the path of its raw answer file. The hooks deny edits to the registry tree; a hand edit
  would not fail the load.
- **A witness writes the registry once**: `evidence.py search` logs itself (`S<n>`, a flow event, the gate re-projected
  under the lock); only the phrase is the witness's, and a registry the integrity preflight refuses takes no log.
- **Territory substance**: a bibliography entry or a TOC heading locates like prose. Treat such a thread as BOUNDARY.
- **STEER and the overrides it applies rest on the user's recorded answer** (honor system by design, memory
  override-by-prompt-not-attestation): the tool validates every correction against its own dead-end predicate and the
  record prints every STEER and BUDGET_ALARM decision, but nothing checks that the actor asked.

## 11. Resume after a stop

A run stops for reasons outside the flow (a budget cap, a network failure, a closed session). Nothing is lost; resume
in this order:
1. `EV flow status --notebook <ID>` first. It lists every OUTSTANDING manifest with its build time, its age and how
   many of its witnesses died (INFRA_STOP).
2. **Open escalations before anything else**: `escalation show`, paste, ask the user, `escalation resolve`.
3. **Each outstanding manifest:**
   - a recorded death (`N witness(es) died`): spawn one fresh witness with the same prompt (`EV manifest prompt <sha>`);
   - no death, and its witness's stop never reached the recorder: ingest it by hand (`EV verdict ingest --agent <id>`),
     whatever it says. A dead one is recorded as a death and the manifest stays open for the retry;
   - a worker job the recorder refused on procedure, when the reader has since changed (plan 0006 K, G7 E1/E3): `flow
     next` row 8 prints `EV verdict ingest --agent <id> --reread` once per run; its output applies if the reader now
     accepts it, else the refusal is recorded again and the run is never re-read twice. A witness verdict is never
     re-read (a refused witness recorded a FAIL on its items);
   - no witness ever ran on it: spawn one, or `manifest void <sha> --reason "..."` when its scope is wrong.
4. **The 12-hour window.** The machine-wide gate treats a notebook as active while its registry was written in the last
   12 hours. After a longer stop the gate goes quiet, but the registry rules do not change. The first flow call makes it
   active again, and every rule above applies as before.
5. Then continue where `flow status` says: the open round, the remediation, the next exit or the CRITIC.
