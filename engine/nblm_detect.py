#!/usr/bin/env python3
"""nblm_detect.py -- the token-level command detector behind the research-agent2 hooks (plan 0002 Phase E1,
T-0002-a-9).

`scan(command)` reads one Bash command the way the shell would split it and reports every program call the
gate cares about: the `notebooklm` CLI (any token whose basename is `notebooklm`, a glob or brace word that
expands to it, `python -m notebooklm`), the evidence CLIs (`evidence.py`, `witness.py`), every variable
assignment (prefix, `env`, `export`, a bare `NAME=value`), and every place the scan could NOT see through
while the text mentions notebooklm (`opaque`). It unwraps `bash -c` / `sh -c` / `zsh -c` strings, `eval`,
`watch`, `env -S`, `$(...)`, backticks, `<(...)`, `>(...)` and here-documents fed to a shell; wrappers such
as `timeout`, `xargs`, `nohup`, `uv run` need no unwrapping because a notebooklm token is found wherever it
stands. `NblmCall` parses the notebooklm argument grammar (global options, subcommand, group verb,
`-n/--notebook`, `--new`, `--help`, `--storage`, `-p/--profile`) and classifies it against the closed
read-only allowlist (`READ_ONLY`): anything else, including a subcommand the CLI adds later, is `gated`.
`notebook_candidates` resolves the notebooks a call may address (flag, then NOTEBOOKLM_NOTEBOOK, then the
CLI's context file) and says whether the answer is certain; the policy fails closed on an uncertain one.

Pure: no environment reads, no sys.path edits, no argparse, no control-plane imports. The one file read is
`notebook_candidates` reading the notebooklm context/config files at paths its caller passes in.

What a token scan cannot see (stated, not engineered around; `evidence.py reconcile-history` is the backstop
that finds any ask the server holds and the registry does not): a script file run by path (`bash x.sh`,
`python3 x.py`), a symlink or copy of the CLI under another name, a command word assembled from variables
without a gated subcommand after it, and a user-typed `!` command if those bypass PreToolUse (T-0002-a-16).

Python 3.9 compatible: the hooks run this interpreter.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

PROGRAM = "notebooklm"
EVIDENCE_SCRIPTS = ("evidence.py", "witness.py")
MAX_DEPTH = 8                      # nested -c / $(...) / eval levels before the scan gives up (opaque)
MAX_SCAN_CHARS = 64 * 1024         # longer commands are opaque (stdlib shlex is quadratic on long tokens)

# notebooklm global options that take a value (click: `--opt VALUE`, `--opt=VALUE`, `-pVALUE`).
GLOBAL_VALUE_OPTS = {"--storage", "-p", "--profile", "--backend"}
# Subcommand options that take a value: skipped when looking for a group verb, so a value is never
# mistaken for the verb (a misparse only ever lands outside READ_ONLY, which fails closed).
VALUE_OPTS = {"-n", "--notebook", "-c", "--conversation-id", "-s", "--source", "-t", "--note-title", "-l", "--limit",
              "--prompt-file", "--mode", "--persona", "--response-length", "--request-timeout", "--timeout",
              "--storage", "-p", "--profile", "--backend", "--json-path", "-o", "--output", "--format", "--type"}
GROUPS = {"source", "artifact", "note", "label", "collection", "share", "research", "profile", "agent", "skill",
          "language", "mcp", "auth", "generate", "download"}
# The closed allowlist of calls that neither ask the notebook anything nor change it. (sub, None) allows the
# subcommand with any verb; (sub, verb) one group verb. `history` is read-only only without --save.
READ_ONLY = {("", None), ("list", None), ("status", None), ("usage", None), ("doctor", None), ("login", None),
             ("use", None), ("clear", None), ("completion", None), ("metadata", None), ("history", None),
             ("auth", None), ("source", "list"), ("source", "get"), ("source", "fulltext"), ("source", "stale"),
             ("source", "wait"), ("note", "list"), ("note", "get"), ("profile", "list"), ("language", "get"),
             ("language", "list"), ("agent", "show"), ("skill", "show"), ("skill", "status")}
# Words that make a variable-named command suspicious (`$X ask "q"`): every notebooklm subcommand that is not
# read-only (the CLI's own list, 0.8.5).
GATED_WORDS = {"ask", "summary", "configure", "suggest-prompts", "suggest-next-steps", "artifact", "generate",
               "history", "note", "research", "source", "delete", "rename", "copy", "create", "share", "label",
               "collection", "download", "language", "profile", "mcp", "skill", "agent"}
READ_ONLY_SUBS = {sub for sub, verb in READ_ONLY if verb is None}

SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "ash", "fish"}
STRING_RUNNERS = {"eval", "watch"}            # run their (joined) arguments as a shell command
CODE_FLAGS = {"python": {"-c"}, "pypy": {"-c"}, "node": {"-e", "-p", "--eval", "--print"}, "perl": {"-e", "-E"},
              "ruby": {"-e"}, "php": {"-r"}, "osascript": {"-e"}, "lua": {"-e"}, "rscript": {"-e"},
              "bun": {"-e", "--eval"}, "deno": {"eval"}, "awk": set(), "gawk": set()}
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "case", "esac", "{", "}", "!",
            "function", "time", "in", "select", "coproc"}
OPERATORS = {";", ";;", "&", "&&", "|", "||", "|&", "\n", "(", ")", ";&", ";;&"}
REDIRECTS = {"<", ">", ">>", "<<", "<<<", "<<-", ">&", "<&", "&>", "&>>", ">|", "<>"}
ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\+?)=")
HEREDOC_OP_RE = re.compile(r"<<(-?)[ \t]*(['\"]?)((?!__RA2_)[A-Za-z_][A-Za-z0-9_.-]*)\2")
PLACEHOLDER = "__RA2_SUBST_{}__"
HEREDOC_MARK = "__RA2_HEREDOC_{}__"
HEREDOC_MARK_RE = re.compile(r"__RA2_HEREDOC_(\d+)__")
SUBST_MARK = "__RA2_SUBST_"
SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
# Text that can set the CLI's environment invisibly to a token scan: the context file is then not the CLI's
# certain choice (the NOTEBOOKLM_NOTEBOOK env var outranks it).
ENV_HIDING_RE = re.compile(r"(?:^|[\s;&|(])(?:(?:source|eval|read)\b|\.(?=\s)|set\s+-a\b"
                           r"|export\s+[A-Za-z_]\w*\s*(?:$|[;&|\n)]))|NOTEBOOKLM_", re.IGNORECASE)
_FLAT_SPLIT_RE = re.compile(r"[;&|()<>`\n]+|\$\(")
_PY_RE = re.compile(r"(?:python|pypy)[0-9.]*")


@dataclass
class NblmCall:
    """One notebooklm invocation: the arguments after the program (or after `-m notebooklm`), the environment
    assignments in effect for it, and how it was found."""
    argv: List[str]
    env: Dict[str, str] = field(default_factory=dict)
    via: str = "program"                      # program | glob | python -m
    script_env: Dict[str, str] = field(default_factory=dict)   # unexported NAME=value earlier in the script
    env_hidden: bool = False                  # the command can set the CLI's environment out of a token's sight

    def _globals(self) -> Tuple[Dict[str, str], int]:
        opts: Dict[str, str] = {}
        i = 0
        while i < len(self.argv):
            tok = self.argv[i]
            if not tok.startswith("-") or tok == "-":
                break
            name, eq, val = tok.partition("=")
            if eq and name in GLOBAL_VALUE_OPTS:
                opts[name] = val
            elif tok in GLOBAL_VALUE_OPTS:
                opts[tok] = self.argv[i + 1] if i + 1 < len(self.argv) else ""
                i += 1
            elif tok.startswith("-p") and len(tok) > 2 and not tok.startswith("--"):
                opts["-p"] = tok[2:]
            else:
                opts[tok] = ""
            i += 1
        return opts, i

    @property
    def sub(self) -> str:
        """The subcommand ('' for a bare `notebooklm` or one with only global options)."""
        _, i = self._globals()
        return self.argv[i] if i < len(self.argv) else ""

    @property
    def rest(self) -> List[str]:
        """The tokens after the subcommand."""
        _, i = self._globals()
        return self.argv[i + 1:]

    @property
    def verb(self) -> Optional[str]:
        """A group's verb (`source fulltext`), skipping option values; None for a plain subcommand."""
        if self.sub not in GROUPS:
            return None
        skip = False
        for tok in self.rest:
            if skip:
                skip = False
                continue
            if tok == "--":
                continue
            if tok.startswith("-"):
                skip = tok in VALUE_OPTS
                continue
            return tok
        return ""

    def _flag_values(self, short: str, long: str) -> List[str]:
        out: List[str] = []
        args = self.argv
        for i, tok in enumerate(args):
            if tok == "--":
                break
            if tok in (short, long):
                out.append(args[i + 1] if i + 1 < len(args) else "")
            elif tok.startswith(long + "="):
                out.append(tok[len(long) + 1:])
            elif short and tok.startswith(short) and len(tok) > len(short) and not tok.startswith("--"):
                out.append(tok[len(short):])
        return out

    @property
    def notebooks(self) -> List[str]:
        """Every `-n/--notebook` value (click keeps the last; all are candidates)."""
        return self._flag_values("-n", "--notebook")

    @property
    def profile(self) -> Optional[str]:
        opts, _ = self._globals()
        return opts.get("-p") or opts.get("--profile") or None

    @property
    def storage(self) -> Optional[str]:
        opts, _ = self._globals()
        return opts.get("--storage") or None

    def has(self, flag: str) -> bool:
        """Whether `flag` is given as an option: the value of a value-taking option (`-s --help`) is a value, as
        click parses it, never a flag."""
        skip = False
        for tok in self.argv:
            if skip:
                skip = False
                continue
            if tok == "--":
                return False
            if tok == flag or tok.startswith(flag + "="):
                return True
            skip = tok in VALUE_OPTS
        return False

    @property
    def new(self) -> bool:
        """`--new`: deletes the server-side conversation, the audit trail reconcile-history reads."""
        return self.has("--new")

    @property
    def help(self) -> bool:
        return self.has("--help") or self.has("--version")

    @property
    def _help_only(self) -> bool:
        """The call prints help or the version and does nothing else (`--new` never counts as help)."""
        return self.help and not self.new

    @property
    def gated(self) -> bool:
        """True unless the call is on the closed read-only allowlist (or only prints help/version)."""
        if self._help_only:
            return False
        sub = self.sub
        if sub == "history" and self.has("--save"):
            return True
        return (sub, None) not in READ_ONLY and (sub, self.verb) not in READ_ONLY

    @property
    def is_ask(self) -> bool:
        return self.sub == "ask" and not self._help_only

    def label(self) -> str:
        verb = self.verb
        return " ".join(x for x in (PROGRAM, self.sub, verb or "") if x)


@dataclass
class EvidenceCall:
    """One evidence.py / witness.py invocation."""
    script: str                               # the token as written (a path ending in the script name)
    argv: List[str]
    env: Dict[str, str] = field(default_factory=dict)

    @property
    def tool(self) -> str:
        """The script name, case-folded (the macOS disk is case-insensitive: `Evidence.py` is evidence.py)."""
        return os.path.basename(self.script).lower()

    @property
    def verb(self) -> str:
        """`round ask`, `ask`, `claim add`, `verdict` (witness.py): argparse puts the verb(s) first."""
        args = self.argv
        if not args or args[0].startswith("-"):
            return ""
        if self.tool == "evidence.py" and args[0] in EVIDENCE_GROUPS and len(args) > 1 and not args[1].startswith("-"):
            return f"{args[0]} {args[1]}"
        return args[0]

    def option(self, name: str) -> Optional[str]:
        for i, tok in enumerate(self.argv):
            if tok == name:
                return self.argv[i + 1] if i + 1 < len(self.argv) else ""
            if tok.startswith(name + "="):
                return tok[len(name) + 1:]
        return None

    def has(self, name: str) -> bool:
        return any(t == name or t.startswith(name + "=") for t in self.argv)


# evidence.py groups whose verb is the second word (the rest are single verbs: brief, search, ...). `ask` is both: the
# bare `ask --question` / `ask --prompt-file` is the ask (its second word is an option, so the verb stays `ask`), while
# `ask show A<n>` and `ask coverage A<n>` (plan 0003 C4) are read verbs of their own and never count as an ask.
EVIDENCE_GROUPS = {"source", "claim", "finding", "lead", "round", "manifest", "verdict", "recheck", "flow",
                   "territory", "phase", "escalation", "ask", "job"}


@dataclass
class Scan:
    nblm: List[NblmCall] = field(default_factory=list)
    evidence: List[EvidenceCall] = field(default_factory=list)
    assigned: Dict[str, List[str]] = field(default_factory=dict)   # NAME -> every value assigned anywhere
    opaque: List[str] = field(default_factory=list)                # reasons the scan could not see through

    def merge(self, other: "Scan") -> None:
        self.nblm += other.nblm
        self.evidence += other.evidence
        for k, vals in other.assigned.items():
            self.assigned.setdefault(k, []).extend(vals)
        self.opaque += other.opaque

    def assign(self, name: str, value: str) -> None:
        self.assigned.setdefault(name, []).append(value)


# --------------------------------------------------------------------------- lexing


def _flatten(text: str) -> str:
    """The text with line continuations, quotes and backslashes removed, case-folded: how the CLI's name reads
    whatever quoting spells it (`n''otebooklm`, `"NotebookLM"`, `notebook\\<newline>lm`)."""
    return text.replace("\\\n", "").replace("\\", "").replace("'", "").replace('"', "").lower()


def _mentions(text: str) -> bool:
    return PROGRAM in _flatten(text)


def _quote_states(command: str) -> List[str]:
    """Per character: '' outside quotes, "'" inside single quotes, '"' inside double quotes (backslash escapes
    outside single quotes honoured), the way bash reads them."""
    states: List[str] = []
    state, i, n = "", 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and state != "'":
            states += [state, state] if i + 1 < n else [state]
            i += 2
            continue
        if state == "" and ch in ("'", '"'):
            states.append(state)
            state = ch
        elif state == ch:
            state = ""
            states.append(state)
        else:
            states.append(state)
        i += 1
    return states[:n]


def _cut_heredocs(command: str, bodies: List[str]) -> str:
    """Here-document bodies out of the text (they are data, unless a shell reads them): returns the command
    with each `<<WORD` replaced by a marker; the bodies are appended to `bodies` (shared with nested scans, so
    a marker inside `$(...)` still resolves). One pass that tracks quotes itself, as bash does: a `<<` inside
    quotes is no here-document, and a body is never read for quotes (an unbalanced quote in a Python body
    must not hide the next here-document, pyreview Phase E)."""
    out: List[str] = []
    pending: List[Tuple[str, bool]] = []
    state, i, n = "", 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and state != "'":
            out.append(command[i:i + 2])
            i += 2
            continue
        if state:
            if ch == state:
                state = ""
            out.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            state = ch
            out.append(ch)
            i += 1
            continue
        if command.startswith("<<", i) and not command.startswith("<<<", i) and not (i > 0 and command[i - 1] == "<"):
            m = HEREDOC_OP_RE.match(command, i)
            if m:
                pending.append((m.group(3), m.group(1) == "-"))
                bodies.append("")
                out.append("<< " + HEREDOC_MARK.format(len(bodies) - 1))
                i = m.end()
                continue
        if ch == "\n" and pending:
            out.append("\n")
            i += 1
            base = len(bodies) - len(pending)
            for k, (word, strip_tabs) in enumerate(pending):
                bodies[base + k], i = _read_heredoc_body(command, i, word, strip_tabs)
            pending = []
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _read_heredoc_body(command: str, i: int, word: str, strip_tabs: bool) -> Tuple[str, int]:
    """The body lines from `i` up to the delimiter line; (body, index after the delimiter line)."""
    lines: List[str] = []
    while i <= len(command):
        j = command.find("\n", i)
        line = command[i:] if j < 0 else command[i:j]
        i = len(command) + 1 if j < 0 else j + 1
        if (line.lstrip("\t") if strip_tabs else line) == word:
            break
        lines.append(line)
    return "\n".join(lines), min(i, len(command))


def _cut_substitutions(command: str) -> Tuple[str, List[str], List[str]]:
    """`$(...)`, `<(...)`, `>(...)` and backticks out of the text, nesting-aware, outside single quotes only
    (bash runs them inside double quotes, never inside single ones); each becomes a placeholder glued to its
    word, so `NAME=$(...)` stays one assignment. Returns (text, inner commands, problems)."""
    states = _quote_states(command)
    out: List[str] = []
    inner: List[str] = []
    problems: List[str] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if states[i] == "'":
            out.append(ch)
            i += 1
            continue
        if ch in "$<>" and i + 1 < n and command[i + 1] == "(":
            depth, j = 1, i + 2
            while j < n and depth:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                j += 1
            if depth:
                problems.append("unbalanced $( ... )")
                out.append(command[i:])
                break
            inner.append(command[i + 2:j - 1])
            out.append(PLACEHOLDER.format(len(inner) - 1))
            i = j
            continue
        if ch == "`":
            j = command.find("`", i + 1)
            if j < 0:
                problems.append("unbalanced backtick")
                out.append(command[i:])
                break
            inner.append(command[i + 1:j])
            out.append(PLACEHOLDER.format(len(inner) - 1))
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), inner, problems


def _tokens(text: str) -> List[str]:
    """shlex with bash's word rules as far as the gate needs them. No comment stripping: shlex starts a comment
    at a `#` inside a word (`a#b`, `${#X}`, `http://h/#f`), which bash never does, and a real comment that names
    the CLI is then scanned, which fails closed."""
    lx = shlex.shlex(text, posix=True, punctuation_chars=";&|<>()\n")
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    lx.commenters = ""
    return list(lx)


def _simple_commands(tokens: List[str], heredocs: List[str]) -> List[Tuple[List[str], List[int]]]:
    """Split at control operators; drop redirections and their targets, and the fd word before a redirect
    (`2>`, `{fd}>`: shlex splits it off as a word). A here-doc marker or a `<<<` here-string is kept apart
    (appended to `heredocs`) so the command that reads it is known. Returns [(words, heredoc indices)]."""
    cmds: List[Tuple[List[str], List[int]]] = []
    words: List[str] = []
    docs: List[int] = []
    skip = ""
    for tok in tokens:
        if skip:
            m = HEREDOC_MARK_RE.fullmatch(tok)
            if m and int(m.group(1)) < len(heredocs):
                docs.append(int(m.group(1)))
            elif skip == "<<<":
                heredocs.append(tok)
                docs.append(len(heredocs) - 1)
            skip = ""
            continue
        if tok in OPERATORS:
            if words or docs:
                cmds.append((words, docs))
            words, docs = [], []
            continue
        if tok in REDIRECTS or (tok and set(tok) <= set("<>&|") and tok not in OPERATORS):
            if words and (words[-1].isdigit() or re.fullmatch(r"\{\w+\}", words[-1])):
                words.pop()
            skip = tok
            continue
        words.append(tok)
    if words or docs:
        cmds.append((words, docs))
    return cmds


def _flat_spellings(command: str) -> int:
    """The fail-closed backstop (used while a schema-2 flow is guarded): how many times the flattened text
    (`_flatten`, split at every shell separator) names the CLI followed by something that is not a read-only
    call. A spelling the structured scan follows is counted by both; one it does not follow (a quoting or
    nesting form the lexer reads differently from bash) shows up as a surplus and makes the command opaque."""
    count = 0
    for segment in _FLAT_SPLIT_RE.split(_flatten(command)):
        words = [w.lstrip("${").rstrip("}") for w in segment.split()]
        for k, w in enumerate(words):
            if _is_program(w) is None and not (w == "-m" and k + 1 < len(words) and words[k + 1].startswith(PROGRAM)) \
                    and not w.startswith("-m" + PROGRAM):
                continue
            start = k + 2 if w == "-m" else k + 1
            rest = words[start:]
            call = NblmCall(argv=rest)
            if not _looks_like_cli_args(rest) or not call.gated:
                continue
            count += 1
    return count


# --------------------------------------------------------------------------- scanning


def _expand_braces(word: str) -> List[str]:
    """One level of `{a,b}` brace expansion (enough to see `noteb{ook,}lm`)."""
    m = re.search(r"\{([^{}]*,[^{}]*)\}", word)
    if not m:
        return [word]
    return [word[:m.start()] + alt + word[m.end():] for alt in m.group(1).split(",")]


def _is_program(word: str) -> Optional[str]:
    """How `word` names the notebooklm CLI ('program', 'glob') or None. Case-folded (the disk is
    case-insensitive). A glob counts when it matches the name and holds at least one literal character (`*lm`,
    `n*m`); a bare `*` or `?` does not."""
    base = os.path.basename(word).lower()
    if base == PROGRAM:
        return "program"
    for alt in _expand_braces(base):
        if alt == PROGRAM:
            return "glob"
        literal = re.sub(r"\[[^\]]*\]|[*?]", "", alt)
        if alt != literal and literal and fnmatch.fnmatchcase(PROGRAM, alt):
            return "glob"
    return None


def _looks_like_cli_args(argv: List[str]) -> bool:
    """A notebooklm token followed by a path or prose is a path (`ls ~/.claude/skills/notebooklm`), not a call."""
    if not argv:
        return True
    first = argv[0]
    return first.startswith("-") or "$" in first or bool(re.fullmatch(r"[a-z][a-z0-9-]*", first))


def _interpreter(word: str) -> Optional[str]:
    base = os.path.basename(word).lower()
    if _PY_RE.fullmatch(base):
        return "python" if base.startswith("python") else "pypy"
    base = re.sub(r"[0-9.]+$", "", base)
    return base if base in CODE_FLAGS else None


def _python_module(words: List[str], i: int) -> Optional[int]:
    """If words[i] is a python running `-m notebooklm[.x]`, the index where the CLI's own argv starts."""
    j = i + 1
    while j < len(words):
        tok = words[j]
        if tok == "-m" and j + 1 < len(words):
            mod = words[j + 1]
            return j + 2 if mod == PROGRAM or mod.startswith(PROGRAM + ".") else None
        if tok.startswith("-m") and len(tok) > 2:
            mod = tok[2:]
            return j + 1 if mod == PROGRAM or mod.startswith(PROGRAM + ".") else None
        if tok in ("-c", "--") or not tok.startswith("-"):
            return None
        j += 2 if tok in ("-X", "-W", "-Q") else 1
    return None


def _shell_script(words: List[str], i: int) -> Tuple[Optional[str], bool]:
    """(the -c script of the shell at words[i], whether the shell reads its script from stdin). Bash reads
    every option first (`-c -e`, `-c --`, `--rcfile F -c`) and runs the first non-option word."""
    j = i + 1
    command_mode = False
    while j < len(words):
        tok = words[j]
        if tok == "--":
            j += 1
            break
        if tok.startswith("-") or tok.startswith("+"):
            if not tok.startswith("--") and "c" in tok[1:]:
                command_mode = True
            j += 2 if tok in SHELL_VALUE_OPTS else 1
            continue
        break
    if command_mode:
        return (words[j] if j < len(words) else ""), False
    return None, j >= len(words)


def _leading_env(words: List[str]) -> Tuple[Dict[str, str], List[str], List[str]]:
    """Strip leading NAME=value assignments, `env [-i] [-u NAME] [-S STRING] NAME=value` and keywords,
    returning (the assignments, the remaining words, the `env -S` strings, which env runs as a command).
    Walks an index (a pop(0) loop is quadratic on a long assignment run)."""
    env: Dict[str, str] = {}
    split: List[str] = []
    k, n = 0, len(words)
    while k < n:
        tok = words[k]
        if tok in KEYWORDS:
            k += 1
        elif ASSIGN_RE.match(tok):
            name, _, val = tok.partition("=")
            env[name.rstrip("+")] = val
            k += 1
        elif os.path.basename(tok) == "env":
            k += 1
            while k < n and words[k].startswith("-"):
                opt = words[k]
                k += 1
                if opt in ("-S", "--split-string") and k < n:
                    split.append(words[k])
                    k += 1
                elif opt.startswith("-S") and len(opt) > 2:
                    split.append(opt[2:])
                elif opt in ("-u", "--unset", "-C", "--chdir") and k < n:
                    k += 1
        else:
            break
    return env, words[k:], split


def _mention_tails(words: List[str]) -> List[bool]:
    """tail[j]: whether words[j:] names the CLI, built once from the end (the name holds no space, so it never
    spans a join): linear where re-joining every suffix was cubic on a long word list."""
    tail = [False] * (len(words) + 1)
    for j in range(len(words) - 1, -1, -1):
        tail[j] = tail[j + 1] or _mentions(words[j])
    return tail


def scan(command: str, depth: int = 0, heredocs: Optional[List[str]] = None) -> Scan:
    """Every notebooklm / evidence call in one Bash command, every assignment, every blind spot. At the top
    level the flattened backstop (`_flat_spellings`) runs too: a CLI spelling it counts beyond the gated calls
    the structured scan found is reported opaque."""
    out = Scan()
    if len(command) > MAX_SCAN_CHARS:          # shlex builds tokens quadratically; past this, read nothing
        out.opaque.append(f"command longer than the {MAX_SCAN_CHARS // 1024} KiB the scanner reads")
        return out
    mentioned = _mentions(command)
    if depth > MAX_DEPTH:
        if mentioned:
            out.opaque.append("nesting deeper than the scanner follows")
        return out
    top = heredocs is None
    heredocs = [] if heredocs is None else heredocs
    text = _cut_heredocs(command.replace("\\\n", ""), heredocs)
    text, inner, problems = _cut_substitutions(text)
    if problems and mentioned:
        out.opaque += problems
    for sub in inner:
        out.merge(scan(sub, depth + 1, heredocs))
    try:
        tokens = _tokens(text)
    except ValueError as exc:
        if mentioned:
            out.opaque.append(f"unparseable ({exc})")
        return out
    ctx = _ScanCtx(heredocs=heredocs, out=out, depth=depth, mentioned=mentioned)
    for words, docs in _simple_commands(tokens, heredocs):
        _scan_simple(words, docs, ctx)
    if ENV_HIDING_RE.search(command):
        for call in out.nblm:
            call.env_hidden = True
    if top and mentioned and _flat_spellings(command) > sum(1 for c in out.nblm if c.gated):
        out.opaque.append(f"the text spells {PROGRAM} in a form the parser does not follow")
    return out


@dataclass
class _ScanCtx:
    """The state one `scan` level shares across its simple commands: the here-document bodies, the script's
    shell variables and exports so far, the result, the nesting depth, whether the whole text names the CLI."""
    heredocs: List[str]
    out: Scan
    depth: int
    mentioned: bool
    script_env: Dict[str, str] = field(default_factory=dict)
    exported: Dict[str, str] = field(default_factory=dict)
    _armed: Dict[str, Tuple[List[str], List[bool]]] = field(default_factory=dict, repr=False)

    def nested(self, text: str) -> None:
        self.out.merge(scan(text, self.depth + 1, self.heredocs))

    def armed(self, w: List[str], interp: str) -> List[bool]:
        """armed[j]: whether some word at or after j is one of the interpreter's code flags (any word when it
        has none) followed, there or later, by a word naming the CLI. Built once per command and interpreter
        kind: rebuilt per interpreter word it made a command of interpreter words quadratic (17 s at 64 KiB)."""
        hit = self._armed.get(interp)
        if hit is None or hit[0] is not w:
            flags, tail = CODE_FLAGS[interp], _mention_tails(w)
            arm = [False] * (len(w) + 1)
            for j in range(len(w) - 1, -1, -1):
                arm[j] = arm[j + 1] or ((w[j] in flags or not flags) and tail[j])
            hit = self._armed[interp] = (w, arm)
        return hit[1]


def _scan_simple(words: List[str], docs: List[int], ctx: _ScanCtx) -> None:
    """One simple command: its assignments, then the first notebooklm / evidence / interpreter / shell /
    string-runner word in it."""
    env, w, split = _leading_env(words)
    for k, v in env.items():
        ctx.out.assign(k, v)
    for text in split:
        ctx.nested(text)
    if not w:                                 # a bare `NAME=value`: a shell variable for the rest of the script
        ctx.script_env.update(env)
        _flag_docs(docs, ctx.heredocs, None, ctx.out)
        return
    head = os.path.basename(w[0])
    if head in ("export", "declare", "typeset", "readonly", "local"):
        exporting = head == "export" or any(t.startswith("-") and "x" in t for t in w[1:])
        for tok in w[1:]:
            if ASSIGN_RE.match(tok):
                name, _, val = tok.partition("=")
                ctx.out.assign(name.rstrip("+"), val)
                (ctx.exported if exporting else ctx.script_env)[name.rstrip("+")] = val
        return
    if _scan_words(w, docs, {**ctx.exported, **env}, ctx):
        return
    _flag_docs(docs, ctx.heredocs, head, ctx.out)


# Each handler looks at w[i]: None when the word is not its kind (the next handler, then the next word, is
# tried); a bool when it is, which stops the scan of this command (True: a shell consumed the here-documents).
Handler = Callable[[List[str], int, List[int], Dict[str, str], _ScanCtx], Optional[bool]]


def _on_program(w: List[str], i: int, docs: List[int], call_env: Dict[str, str], ctx: _ScanCtx) -> Optional[bool]:
    via = _is_program(w[i])
    if not (via and _looks_like_cli_args(w[i + 1:])):
        return None
    ctx.out.nblm.append(NblmCall(argv=w[i + 1:], env=dict(call_env), via=via, script_env=dict(ctx.script_env)))
    return False


def _on_evidence(w: List[str], i: int, docs: List[int], call_env: Dict[str, str], ctx: _ScanCtx) -> Optional[bool]:
    if not (os.path.basename(w[i]).lower() in EVIDENCE_SCRIPTS and _runs_script(w, i)):
        return None
    ctx.out.evidence.append(EvidenceCall(script=w[i], argv=w[i + 1:], env=dict(call_env)))
    return False


def _on_runner(w: List[str], i: int, docs: List[int], call_env: Dict[str, str], ctx: _ScanCtx) -> Optional[bool]:
    base = os.path.basename(w[i])
    if base not in STRING_RUNNERS:
        return None
    args = [t for t in w[i + 1:] if not t.startswith("-")] if base == "watch" else w[i + 1:]
    ctx.nested(" ".join(args))
    return False


def _on_interpreter(w: List[str], i: int, docs: List[int], call_env: Dict[str, str],
                    ctx: _ScanCtx) -> Optional[bool]:
    """`python -m notebooklm`, or inline code that names the CLI (opaque). Any other interpreter word is not
    a call (`python3 .../evidence.py`: the script is the next word); it is never a shell name, and
    `_on_var_command` skips it (`$VENV/bin/python3 ask` runs a python, not a variable-named CLI)."""
    interp = _interpreter(w[i])
    if interp is None:
        return None
    if interp in ("python", "pypy"):
        start = _python_module(w, i)
        if start is not None:
            ctx.out.nblm.append(NblmCall(argv=w[start:], env=dict(call_env), via="python -m",
                                         script_env=dict(ctx.script_env)))
            return False
    if ctx.armed(w, interp)[i + 1]:
        ctx.out.opaque.append(f"{os.path.basename(w[i])} runs inline code that mentions {PROGRAM}")
        return False
    return None


def _on_shell(w: List[str], i: int, docs: List[int], call_env: Dict[str, str], ctx: _ScanCtx) -> Optional[bool]:
    base = os.path.basename(w[i])
    if base not in SHELLS:
        return None
    script, from_stdin = _shell_script(w, i)
    if script is not None:
        ctx.nested(script)
        return False
    for d in docs:
        ctx.nested(ctx.heredocs[d])
    if from_stdin and not docs and ctx.mentioned:
        ctx.out.opaque.append(f"{base} reads its script from a pipe")
    return bool(docs)


def _on_var_command(w: List[str], i: int, docs: List[int], call_env: Dict[str, str],
                    ctx: _ScanCtx) -> Optional[bool]:
    if not ("$" in w[i] and i + 1 < len(w) and w[i + 1] in GATED_WORDS) or _interpreter(w[i]) is not None:
        return None
    ctx.out.opaque.append(f"a command named by a variable ({w[i]}) runs `{w[i + 1]}`")
    return False


_HANDLERS: Tuple[Handler, ...] = (_on_program, _on_evidence, _on_runner, _on_interpreter, _on_shell,
                                  _on_var_command)


def _scan_words(w: List[str], docs: List[int], call_env: Dict[str, str], ctx: _ScanCtx) -> bool:
    """Try each handler on each word of `w`, in order, and stop at the first that claims a word. True when that
    claim was a shell that consumed the command's here-documents (so they are code, already scanned, not data);
    False otherwise, whether or not a word was claimed."""
    for i in range(len(w)):
        for handler in _HANDLERS:
            claimed = handler(w, i, docs, call_env, ctx)
            if claimed is not None:
                return claimed
    return False


def _runs_script(words: List[str], i: int) -> bool:
    """words[i] (a path ending in evidence.py / witness.py) is run, not merely named: it is the command word,
    or the script argument of a python (`python3 -u .../evidence.py`). `cat evidence.py` is not a call."""
    j = i - 1
    while j >= 0 and words[j].startswith("-"):
        j -= 1
    return j < 0 or _interpreter(words[j]) in ("python", "pypy")


def _flag_docs(docs: List[int], heredocs: List[str], head: Optional[str], out: Scan) -> None:
    """A here-document or here-string no shell reads is data to the scanner; one that names the CLI is a blind
    spot (a script for an interpreter, or a body the cutter mis-delimited), so it is opaque, never silent."""
    for d in docs:
        if _mentions(heredocs[d]):
            out.opaque.append(f"a here-document read by {head or 'the shell'} mentions {PROGRAM}")


def simple_words(command: str) -> List[List[str]]:
    """The word lists of the command's top-level simple commands (here-documents and substitutions cut out,
    redirect targets dropped); [] when the text does not parse. For callers that need the shell's words, not
    the CLI calls (the gate's findings-write rule)."""
    heredocs: List[str] = []
    text, _, _ = _cut_substitutions(_cut_heredocs(command.replace("\\\n", ""), heredocs))
    try:
        return [w for w, _ in _simple_commands(_tokens(text), heredocs) if w]
    except ValueError:
        return []


# --------------------------------------------------------------------------- notebook resolution


def _expand(path: str, user_home: Path) -> Path:
    """`~` against the caller's home (the password database's, never the process $HOME: the module reads no
    environment)."""
    if path == "~" or path.startswith("~/"):
        return user_home / path[2:]
    return Path(path)


def _context_file(home: Path, profile: Optional[str], storage: Optional[str], user_home: Path) -> Path:
    """The notebooklm CLI's context.json for this call (notebooklm.paths.get_context_path)."""
    if storage:
        p = _expand(storage, user_home)
        return p.with_suffix(p.suffix + ".context.json")
    if not profile:
        try:
            cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
            profile = cfg.get("default_profile") if isinstance(cfg, dict) else None
        except (OSError, ValueError):
            profile = None
        profile = profile or "default"
    path = home / "profiles" / profile / "context.json"
    if not path.exists() and profile == "default":
        path = home / "context.json"
    return path


def _unsure(value: Optional[str]) -> bool:
    """A value the scan cannot know: a shell expansion or a command substitution."""
    return bool(value) and any(m in str(value) for m in ("$", "`", SUBST_MARK))


def notebook_candidates(call: NblmCall, hook_env: Mapping[str, str], user_home: Path) -> Tuple[Set[str], bool]:
    """(every notebook id or id prefix this call may address, whether the set is certain), in the CLI's own
    precedence: an explicit `-n/--notebook` (an option beats its env var and the context file), then
    NOTEBOOKLM_NOTEBOOK, then the profile's context file. Certain means the CLI's choice is the one value
    found: a flag, an own prefix/export env value, or the context file alone. Uncertain when a value is a shell
    expansion or substitution, when a weaker env source (a hook-environment value, an unexported script
    variable) competes with the context file, or when the command can set the CLI's environment out of a
    token's sight (`source`, `eval`, `read`, `set -a`, a bare `export NAME`, any NOTEBOOKLM_ text); the policy
    then treats every candidate as addressed."""
    flags = [v for v in call.notebooks if v]
    if flags:
        return set(flags), not any(_unsure(v) for v in flags)
    own = call.env.get("NOTEBOOKLM_NOTEBOOK")
    if own:
        return {own}, not _unsure(own)          # a prefix assignment binds this call whatever was sourced before
    cands: Set[str] = set()
    weak = [v for v in (call.script_env.get("NOTEBOOKLM_NOTEBOOK"), hook_env.get("NOTEBOOKLM_NOTEBOOK")) if v]
    cands.update(weak)
    home_raw = call.env.get("NOTEBOOKLM_HOME") or call.script_env.get("NOTEBOOKLM_HOME") \
        or hook_env.get("NOTEBOOKLM_HOME")
    home = _expand(home_raw, user_home) if home_raw else user_home / ".notebooklm"
    profile = call.profile or call.env.get("NOTEBOOKLM_PROFILE") or call.script_env.get("NOTEBOOKLM_PROFILE") \
        or hook_env.get("NOTEBOOKLM_PROFILE")
    try:
        ctx = json.loads(_context_file(home, profile, call.storage, user_home).read_text(encoding="utf-8"))
        nb = ctx.get("notebook_id") if isinstance(ctx, dict) else None
        if isinstance(nb, str) and nb:
            cands.add(nb)
    except (OSError, ValueError):
        pass
    script_cli_env = any(k.startswith("NOTEBOOKLM_") for k in call.script_env)
    certain = (len(cands) == 1 and not weak and not script_cli_env and not call.env_hidden
               and not any(_unsure(v) for v in (home_raw, profile, call.storage)))
    return cands, certain


def prefix_matches(candidate: str, known: Iterable[str]) -> List[str]:
    """The known notebook ids a (possibly partial) id addresses, as notebooklm resolves partial ids."""
    c = candidate.strip().lower()
    if not c:
        return []
    return sorted(k for k in known if k.lower().startswith(c))
