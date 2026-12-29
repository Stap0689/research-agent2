# Generation options, timing, language and chat settings

Contents:

- [Types and options](#types-and-options)
- [Timing](#timing)
- [Language](#language)
- [Chat settings](#chat-settings)
- [Source limits](#source-limits)

Options below are from v0.8.7. `notebooklm generate <type> --help` has the current list.

## Types and options

Every type accepts `-n` and `--json`. All except `revise-slide` accept `-s <source_id>`, which you can repeat. All except `mind-map` accept `--retry N`, which retries rate limits with increasing delays, and `--prompt-file PATH` for long instructions.

| Type | Options | Downloads as |
|---|---|---|
| `audio` | `--format` deep-dive, brief, critique, debate. `--length` short, default, long | `.m4a` |
| `video` | `--format` explainer, brief, cinematic, short. `--style` auto, custom, classic, whiteboard, kawaii, anime, watercolor, retro-print, heritage, paper-craft | `.mp4` |
| `slide-deck` | `--format` detailed, presenter. `--length` default, short | `.pdf`, or `.pptx` with `download slide-deck --format pptx` |
| `revise-slide` | `--artifact <id>` and `--slide N`, both required. Slides count from 0 | Download the deck again |
| `infographic` | `--orientation` landscape, portrait, square. `--detail` concise, standard, detailed. `--style` auto, sketch-note, professional, bento-grid, editorial, instructional, bricks, clay, anime, kawaii, scientific | `.png` |
| `report` | `--format` briefing-doc, study-guide, blog-post, custom. `--append "extra instructions"` | `.md` |
| `mind-map` | `--kind` interactive, note-backed. `--instructions "..."` | `.json` |
| `quiz` | `--difficulty` easy, medium, hard. `--quantity` fewer, standard, more. `--question-types` | `.json`, or `--format markdown` or `html` on download |
| `flashcards` | `--difficulty` and `--quantity`, as for quiz | `.json`, or `--format markdown` or `html` on download |

Details that are easy to get wrong:

- **Data tables:** NotebookLM no longer creates new ones, and `generate data-table` only warns. Use `ask` to request CSV text. `download data-table` still exports existing tables.
- **Video styles:** `--style` doesn't apply to the cinematic or short formats. `--style custom` needs `--style-prompt`.
- **Cinematic video:** needs Google AI Ultra.
- **Custom reports:** put the prompt in the description. `--append` only affects the built-in formats.
- **Slide orientation:** there's no option. Ask for "9:16 portrait" in the description. Revising a slide can't change it.
- **Mind maps:** the CLI waits and returns the finished map. The server may ignore `--instructions` for the note-backed kind.

## Timing

Typical times come from earlier use and vary a lot. The timeouts are upper limits, so a high one costs nothing when the job finishes early.

| Operation | Typical time | `--timeout` |
|---|---|---|
| Source processing | 30 seconds to 10 minutes | 600 |
| Fast research | 30 seconds to 2 minutes | 180 |
| Deep research | 15 to 30 minutes or more | 1800 |
| Quiz, flashcards, report | 5 to 15 minutes | 900 |
| Slide deck, infographic | Not recorded | 900 |
| Audio | 10 to 20 minutes | 1200 |
| Video | 15 to 45 minutes | 2700 |
| Cinematic video | 30 to 40 minutes | 3600 |

When checking a status by hand, leave 15 to 30 seconds between checks.

## Language

Set the language for one artifact with `--language`:

```bash
notebooklm generate audio "instructions" -n <nb> --language ja --json
```

`notebooklm language set <code>` changes it for every notebook in the account, so ask first. `--local` limits the change to this computer's config.

Common codes: `en`, `zh_Hans` (Simplified Chinese), `zh_Hant` (Traditional Chinese), `ja`, `ko`, `es`, `fr`, `de`, `pt_BR`. `notebooklm language list` shows all of them.

## Chat settings

`configure` sets how chat behaves in one notebook:

```bash
notebooklm configure -n <nb> --persona "You are a research analyst. Cite sources by name." --response-length longer
notebooklm configure -n <nb> --mode learning-guide
```

- `--mode`: default, learning-guide, concise, detailed.
- `--persona`: a custom prompt of up to 10,000 characters.
- `--response-length`: default, longer, shorter.

`--mode` can't be combined with the other two, and setting a mode replaces a custom persona. Running `configure` with no options resets everything to the defaults.

## Source limits

Sources per notebook, from Google's published limits as of July 2026: Standard 50, Plus 100, Pro 300, Ultra 500 or 600 depending on the plan. Google applies these limits, not the CLI. [Current limits](https://support.google.com/notebooklm/answer/16213268).

Supported sources: web pages, YouTube links, PDF, text, Markdown and Word files, audio, video, images, and Google Drive documents.
