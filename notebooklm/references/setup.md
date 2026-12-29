# Setup, login and parallel agents

## Install

Needs Python 3.10 or later. Installing changes the user's environment, so ask first.

```bash
pip install "notebooklm-py[browser]"
```

Install from PyPI or a release tag, never from the `main` branch, which can hold unreleased changes.

If pip reports `externally-managed-environment`, don't use `--break-system-packages`. Use `uv tool install "notebooklm-py[browser]"` or the `pipx` equivalent. For application code, install into the project's own environment.

## Login

| Situation | Command |
|---|---|
| A computer with a display | `notebooklm login` |
| No display, but a signed-in browser | Install the `[cookies]` extra, then `notebooklm login --browser-cookies <browser>` |
| Not sure which account the browser holds | `notebooklm auth inspect --browser <browser>` |
| Login worked before and has gone stale | `notebooklm auth refresh` |

Validate every login with `notebooklm auth check --test --json`.

## Unattended and CI use

Copied cookies expire, so prefer a master token. Install the `[headless]` extra plus `[browser]`, then on a trusted workstation run:

```bash
notebooklm login --master-token --account <email>
```

Copy the resulting `master_token.json` to the target machine's profile folder, by default `~/.notebooklm/profiles/default/`, with file mode `0600`. Then run `notebooklm auth refresh` there to create `storage_state.json`.

A master token gives lasting access to the whole Google account and survives a password change. Use a dedicated account, keep the token in a secret store, and revoke it if it leaks.

`NOTEBOOKLM_AUTH_JSON` holds the contents of `storage_state.json` for a short-lived job that can't write files. It can't renew itself when the cookies expire.

## Accounts and parallel agents

| Variable | Purpose |
|---|---|
| `NOTEBOOKLM_PROFILE` | Selects a named profile. Use one per account, and one per agent when several run at once |
| `NOTEBOOKLM_HOME` | Moves the whole config folder, by default `~/.notebooklm` |

```bash
export NOTEBOOKLM_PROFILE=agent-1
```

A new profile has no login. Put a copy of `master_token.json` in it and run `notebooklm auth refresh` before use. Never let two agents share one writable `storage_state.json`.

Separate profiles don't replace explicit IDs. Every agent still passes `-n <notebook_id>`.

## Backends

This skill uses the default web backend. An Android backend exists (`--backend android`) with its own login requirements. Use it only if the user asks for it.
