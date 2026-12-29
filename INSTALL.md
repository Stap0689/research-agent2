# Install

You need macOS, Linux or WSL. Native Windows won't work, because the engine uses Unix file locks and the Unix user
database.

## 1. Requirements

- [Claude Code](https://code.claude.com/docs)
- Python 3.9 or later as `python3`
- [notebooklm-py](https://github.com/teng-lin/notebooklm-py) 0.8.7 or later, which itself needs Python 3.10

```bash
uv tool install "notebooklm-py[browser]"     # or: pipx install "notebooklm-py[browser]"
notebooklm login
notebooklm auth check --test --json          # status must be "ok" and token_fetch true
```

The engine runs only `~/.local/bin/notebooklm`, so a different copy on your PATH can't answer in its place. If yours is
installed somewhere else, link it:

```bash
ls ~/.local/bin/notebooklm || { mkdir -p ~/.local/bin && ln -s "$(command -v notebooklm)" ~/.local/bin/notebooklm; }
```

## 2. Copy the files

The hooks expect these exact locations. If you already have either skill, or the older version of this one, move those
folders aside first.

```bash
mkdir -p ~/.claude/skills ~/.claude/hooks ~/projects/research-agent/{control-plane/scripts,observability,library/findings}
cp -R research-agent2 notebooklm ~/.claude/skills/
cp hooks/*.py ~/.claude/hooks/
cp engine/*.py ~/projects/research-agent/control-plane/scripts/
chmod +x ~/.claude/hooks/*.py
```

## 3. Turn on the hooks

Merge `settings-hooks.snippet.json` into `~/.claude/settings.json`. Add its entries to the lists you already have, and
don't replace them. If you're upgrading, remove the old `witness-gate`, `completeness-gate` and `witness-reinject`
entries first.

Don't set `RESEARCH_AGENT_HOME` anywhere other than `~/projects/research-agent`. Some paths are fixed.

## 4. Check it

```bash
python3 -m unittest discover -s tests
python3 ~/projects/research-agent/control-plane/scripts/evidence.py --help
```

Restart Claude Code, then try a small question before you trust it with a big one.
