---
name: notebooklm
description: Operates Google NotebookLM (renamed Gemini Notebook) through the notebooklm-py CLI or its Python API. Creates notebooks, adds sources, runs web research, asks grounded questions, and generates and downloads podcasts, videos, slide decks, infographics, reports, quizzes, flashcards and mind maps. Use when the user types /notebooklm, mentions NotebookLM, Gemini Notebook or notebooklm-py, or asks for something it makes, such as "create a podcast about X", "turn this into an audio overview" or "make flashcards from these documents". Not for the generic Gemini API.
---

# NotebookLM automation

Written for notebooklm-py v0.8.7. Google renamed NotebookLM to Gemini Notebook in July 2026, but the package and the `notebooklm` command kept their names. Versions before 0.8.1 call the old host, so check `notebooklm --version` if requests fail for no clear reason.

Use the CLI for agent work. Use the Python API only when the user wants application code or the CLI can't do the job.

When this file and `notebooklm <command> --help` disagree, trust the help. It matches the installed version.

| Read this | When |
|---|---|
| [references/setup.md](references/setup.md) | Installing, headless or CI login, several accounts, parallel agents |
| [references/generation.md](references/generation.md) | Choosing formats, styles, timeouts, languages, or a chat persona |
| [references/python-api.md](references/python-api.md) | Writing Python against the library |

## Check login first

```bash
notebooklm auth check --test --json
```

Continue only when `.status == "ok"` and `.checks.token_fetch == true`. If not, run `notebooklm login`, which opens a browser, then check again.

`notebooklm status` shows the selected notebook. It doesn't tell you whether login works.

`--test` can refresh and save cookies. Add `--passive` when the check must not change anything, such as while diagnosing a failure.

Never print, log or commit `storage_state.json` or `master_token.json`. Each one grants access to the Google account.

## When to ask first

Run these without asking:

- Read-only commands: `status`, `auth check`, `list`, `source list`, `source search`, `artifact list`, `note list`, `research status`, `language list`, `language get`, `usage`, and `history` without `--save` or `--clear`.
- `create`, `source add`, `configure`, and `ask` without `--save-as-note` or `--new`.
- `use`, but only when no other agent is working.
- `source wait`, `artifact wait` and `research wait` in the background, meaning a subagent or a background shell command.

Ask before running these:

| Command | Reason |
|---|---|
| Any deletion: notebooks, sources (including `source clean`), notes, artifacts, labels (including `label generate --scope all`), collections, profiles | Can't be undone |
| `ask --new` | Permanently deletes the notebook's current conversation |
| `research cancel`, `auth logout`, `clear`, `history --clear` | Discards work or state |
| Any `share` command except `share status` | Changes who can see the notebook |
| `language set` | Changes the output language for the whole account. `--language` on one generate command avoids that |
| `generate` (every type) | Slow, and can hit rate limits |
| `download` (every type) | Writes files |
| `source wait`, `artifact wait` or `research wait` in the main conversation | Blocks it for minutes |
| `ask --save-as-note`, `history --save` | Writes a note |
| `--import-all`, unless the user asked for the found sources to be added | Adds sources to the notebook |

Besides a direct yes, these count as approval:

- The user asked for the finished result, such as "make a podcast from these and download it when it's ready". That approves the generate, wait and download steps for that result.
- The user ran another skill whose written steps include the command. That approves those steps and nothing beyond them.

Approval comes from the user, never from the CLI. Once you have it, pass `--yes`. Some commands, including `ask --new --json` and `share remove --json`, run without a prompt, so a missing prompt is not consent.

## Rules for every workflow

1. **Use `--json` and keep the full IDs.** Partial IDs work but can become ambiguous.

   | Command | ID to keep |
   |---|---|
   | `create` | `.notebook.id` |
   | `source add` | `.source.id`. The reply has no status |
   | `generate <type>` | `.task_id`. This is also the artifact ID for `artifact wait` and for `-a` on a download |
   | `generate mind-map` | None needed. It returns the finished `mind_map`, so don't run `artifact wait` |
   | `source add-research --no-wait` | `.poll_task_id`, or `.task_id` if that's absent. This is the run ID |
   | `research wait --import-all` | `.imported_sources[].id` |

2. **Pass `-n <notebook_id>` on every notebook command.** `notebooklm use` writes a shared context file, so parallel agents overwrite each other's selection. It matters most for `delete`, which removes the currently selected notebook when `-n` is missing. Agents running at the same time also need separate profiles, covered in [references/setup.md](references/setup.md).
3. **Wait for each source before chat or generation.** Require exit 0 and `status == "ready"` from `source wait`. A source that is still processing gives incomplete answers.
4. **Download by artifact ID** with `-a <artifact_id>`. Without it, the CLI picks the latest artifact of that type, which may come from a different run.
5. **Pass `--run-id <run_id>`** to `research wait` and `research status`, so overlapping runs can't be confused.
6. **Don't poll or wait in the main conversation.** Put the wait and the step that depends on it in one background job, joined with `&&`, so the download runs only if the wait succeeds. If there is no way to run in the background, ask to wait in the foreground or give the user the exact commands.

Keep progress updates to a line, and include the ID they refer to.

## Commands

| Goal | Command |
|---|---|
| List or create notebooks | `notebooklm list --json`, `notebooklm create "Title" --json` |
| Copy a notebook with its sources and artifacts | `notebooklm copy "New title" -n <nb> --json` |
| Delete a notebook | `notebooklm delete -n <nb> --yes` |
| Add a URL, YouTube link or file | `notebooklm source add <input> -n <nb> --json` |
| Wait for a source | `notebooklm source wait <src> -n <nb> --timeout 600 --json` |
| Find a passage in the sources, ranked, without using a chat turn | `notebooklm source search "claim or phrase" -n <nb> --limit 10 --json` |
| Read a source's full indexed text | `notebooklm source fulltext <src> -n <nb> --json` |
| Delete a source by ID or exact title | `notebooklm source delete <src> -n <nb> --yes`, `notebooklm source delete-by-title "Exact Title" -n <nb> --yes` |
| Ask, limited to some sources | `notebooklm ask "question" -n <nb> -s <src1> -s <src2> --json` |
| Continue one conversation | `notebooklm ask "question" -n <nb> -c <conversation_id> --json` |
| Save an answer or the history as a note | `notebooklm ask "question" -n <nb> --save-as-note --note-title "Title"`, `notebooklm history -n <nb> --save` |
| Quick one-call source discovery | `notebooklm research discover "query" -n <nb> --json` |
| Generate | `notebooklm generate <type> "instructions" -n <nb> --json` |
| Revise one slide, numbered from 0 | `notebooklm generate revise-slide "change" -n <nb> --artifact <id> --slide 0 --json` |
| Download one artifact, or all of a type | `notebooklm download <type> <path> -n <nb> -a <id>`, `notebooklm download <type> --all -n <nb>` |
| Group notebooks | `notebooklm collection list --json` |
| Check remaining quota | `notebooklm usage --json` |

`collection create` ends with an unknown-write error even when it works. Check `collection list` instead of running it again.

**Leaving sources out.** The CLI has no exclude option. To keep a source out of an answer or an artifact, pass the ones you do want with `-s`. That's faster than deleting and can be undone, so prefer it when the source might be useful later.

**Citations.** `references[].cited_text` in `ask --json` is often a snippet or a heading, not the full passage. Check the wording with `source search` or `source fulltext`.

## Sources to a finished artifact

1. `notebooklm create "Research: topic" --json`
2. `notebooklm source add <input> -n <nb> --json` for each input. If one fails, report it and continue with the rest.
3. `notebooklm source wait <src> -n <nb> --timeout 600 --json` for each source.
4. `notebooklm generate audio "instructions" -n <nb> --json`. Keep `.task_id`.
5. Wait and download in one background job:

   ```bash
   notebooklm artifact wait <task_id> -n <nb> --timeout 1200 --json \
     && notebooklm download audio ./podcast.m4a -a <task_id> -n <nb>
   ```

To analyze documents without generating anything, stop after step 3 and use `ask`.

Set `--timeout` yourself. The defaults are 120 seconds for `source wait` and 300 for `artifact wait`, and a podcast takes 10 to 20 minutes. [references/generation.md](references/generation.md) lists a timeout for each type.

## Deep web research

Fast mode takes up to 2 minutes and suits a specific question. Deep mode takes 15 to 30 minutes or more, suits a broad topic, and only searches the web, not Drive.

1. Count the sources already in the notebook with `source list`.
2. Start without blocking, and keep the run ID:

   ```bash
   notebooklm source add-research "query" -n <nb> --mode deep --no-wait --json
   ```

3. Wait and import in the background:

   ```bash
   notebooklm research wait -n <nb> --run-id <run_id> --import-all --timeout 1800 --json
   ```

   The timeout applies separately to the wait and to the import check, so this can take up to an hour.

4. Count the sources again, then wait for each new one to be ready.

**Short timeouts and duplicates.** Use `--timeout 1800` for deep research and never go below 600. In older versions a short timeout made `research wait --import-all` import every source again on each retry, leaving 3 to 5 copies of each. v0.8.7 sends the import once and skips URLs already in the notebook, but repeat imports can still add duplicates in two cases: the research report has no URL to match, and the skip is lost if the CLI can't list the existing sources first. If the count rises by much more than the run found, sources were duplicated. Get approval to delete the extras before going further.

If the wait times out, the import never started, because it only runs once research finishes. Check `research status` and run the same wait again. If the import step itself fails, check `source list` before repeating it.

## When something fails

Diagnose with read-only commands first: `auth check --test --passive --json`, then the relevant `list` or `status` command. Then tell the user what failed and offer to retry, skip it, or investigate.

Check the exit code before reading the output:

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Known failure: login, not found, rate limit, network, or a timeout in `artifact wait` or `research wait` |
| 2 | Wrong command or option, or a CLI bug. For `source wait` only, 2 means it timed out |
| 130 | Interrupted |

With `--json`, errors look like `{"error": true, "code": "...", "message": "..."}`. Wait commands return `{"status": "timeout", "error": "..."}` instead.

| Problem | What to do |
|---|---|
| `AUTH_ERROR`, or `token_fetch` isn't true | Run `notebooklm auth refresh`, then `notebooklm login` if that fails |
| `RATE_LIMITED`, `GENERATION_FAILED`, or "No result found for RPC ID" | Usually Google's rate limit. Wait 5 to 10 minutes before retrying. Audio, video, quizzes, flashcards, infographics and slide decks hit it most. If it keeps happening, suggest the NotebookLM website |
| `UNCONFIRMED_WRITE` | The change may have gone through. Check the current state before retrying, or you may create a duplicate |
| An artifact failed | With approval, `notebooklm artifact retry <id> -n <nb>` reruns it under the same ID |
| Download fails | Confirm the artifact is `completed` in `artifact list` |
| "No notebook context" | Add `-n <nb>` |
| Protocol error | Google may have changed something. Report the version, command and IDs, and check for a newer release. Don't invent a workaround |

Sources go from `preparing` or `processing` to `ready` or `error`. Artifacts go from `pending` or `in_progress` to `completed`, `failed` or `removed`.

## Updating this skill

This is a customized copy of the skill that ships with notebooklm-py. Don't run `notebooklm skill install`: for a user install it always overwrites this file, which removes the approval rules above.

## Traps

Measured on CLI 0.8.5 in October 2026, and not all rechecked since:

- `history --json` returns at most 50 turns by default, with no warning, and only for the most recent conversation. Pass `--limit N` for longer ones.
- `ask --json` implies `--yes`, so `ask --new --json` deletes the server-side conversation without prompting.
- `source fulltext` can contain `https://lh3.googleusercontent.com/notebooklm/<token>` image links whose token changes on every fetch. Mask it before comparing hashes.
- `source add <path>` refuses a path under `/tmp` on macOS because `/tmp` is a symlink. Use `/private/tmp/...` or `--follow-symlinks`.
- `note save --content -` writes a literal `-` as the note body and exits 0. `note create --content -` reads stdin correctly. Read every note back after writing it.
