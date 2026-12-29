"""End-to-end checks of the hooks and engine, run as real processes in a throwaway home.

    python3 -m unittest discover -s tests

Nothing touches your real home, your settings or NotebookLM: a fake `notebooklm` answers, and the home directory the
hooks read from the password database is redirected by the runner below.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NB = "11111111-2222-4333-8444-555555555555"
RUNNER = """
import os, pwd, runpy, sys, types
home = os.environ["RA2_TEST_HOME"]
pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir=home)
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name="__main__")
"""
FAKE_CLI = '''#!{python}
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
log = Path(__file__).with_name("turns.json")
turns = json.loads(log.read_text()) if log.exists() else []
text = "Plain text storage keeps notes readable for many years. Search indexes can be rebuilt from plain text."
if a[:1] == ["--version"]: print("NotebookLM CLI, version 0.8.7")
elif a[:2] == ["source", "list"]:
    print(json.dumps({{"sources": [{{"id": "aaaaaaaa-0000-4000-8000-000000000001", "title": "Storage study",
          "url": "https://arxiv.org/abs/1", "type": "web_page", "status": "ready"}}], "count": 1}}))
elif a[:2] == ["source", "fulltext"]:
    print(json.dumps({{"source_id": a[2], "title": "Storage study", "content": text, "char_count": len(text)}}))
elif a[:1] == ["history"]:
    print(json.dumps({{"conversation_id": "c1", "qa_pairs": turns}}))
elif a[:1] == ["ask"]:
    turns.append({{"turn": len(turns) + 1, "question": a[-1], "answer": "Plain text keeps notes readable [1]."}})
    log.write_text(json.dumps(turns))
    print(json.dumps({{"answer": turns[-1]["answer"], "conversation_id": "c1", "turn_number": len(turns),
          "references": [{{"citation_number": 1, "source_id": "aaaaaaaa-0000-4000-8000-000000000001",
                           "cited_text": "Plain text storage keeps notes readable for many years."}}]}}))
else: sys.exit("fake CLI: unexpected " + repr(a))
'''


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="ra2-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.scripts = self.home / "projects/research-agent/control-plane/scripts"
        shutil.copytree(REPO / "engine", self.scripts)
        shutil.copytree(REPO / "hooks", self.home / ".claude/hooks")
        shutil.copytree(REPO / "research-agent2", self.home / ".claude/skills/research-agent2")
        cli = self.home / ".local/bin/notebooklm"
        cli.parent.mkdir(parents=True)
        cli.write_text(FAKE_CLI.format(python=sys.executable))
        cli.chmod(0o755)
        self.env = {"PATH": f"{cli.parent}:/usr/bin:/bin", "HOME": str(self.home), "RA2_TEST_HOME": str(self.home),
                    "LANG": "en_US.UTF-8"}

    def run_file(self, path, *args, stdin="", ok=True):
        p = subprocess.run([sys.executable, "-c", RUNNER, str(path), *args], input=stdin, capture_output=True,
                           text=True, env=self.env, cwd=self.home, timeout=60)
        if ok:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def ev(self, *args, ok=True):
        return self.run_file(self.scripts / "evidence.py", *args, "--notebook", NB, ok=ok)

    def w(self, *args):
        return self.run_file(self.scripts / "witness.py", *args)

    def hook(self, name, tool, tool_input, **extra):
        """The deny reason or injected context, '' when the hook stayed silent."""
        p = self.run_file(self.home / f".claude/hooks/{name}.py",
                          stdin=json.dumps({"tool_name": tool, "tool_input": tool_input, "session_id": "s", **extra}))
        self.assertNotIn("Traceback", p.stderr)
        if not p.stdout.strip():
            return ""
        out = json.loads(p.stdout)["hookSpecificOutput"]
        return out.get("permissionDecisionReason") or out.get("additionalContext")

    def bash(self, command, **extra):
        return self.hook("witness-gate", "Bash", {"command": command}, **extra)

    def write(self, path, content="x", hook="completeness-gate"):
        return self.hook(hook, "Write", {"file_path": str(path), "content": content})

    def start_flow(self):
        self.w("init", "--notebook", NB, "--question", "How should notes be stored?", "--mode", "Report")
        self.w("loaded", "--notebook", NB)
        self.ev("dump")
        self.ev("init")

    @property
    def cli_ev(self):
        return f"python3 {self.scripts}/evidence.py"


class NoFlow(Sandbox):
    def test_unrelated_work_passes(self):
        self.assertEqual(self.bash("ls -la && git status"), "")
        self.assertEqual(self.write(self.home / "notes.md", hook="witness-gate"), "")
        self.assertEqual(self.write(self.home / "a/findings/report.md"), "")
        self.assertEqual(self.bash(f"notebooklm ask 'q' -n {NB}"), "")      # a stable research-agent session

    def test_garbage_input_passes(self):
        for name in ("witness-gate", "completeness-gate", "witness-reinject", "research-verdict-recorder"):
            for raw in ("", "not json", "[]", "{}"):
                p = self.run_file(self.home / f".claude/hooks/{name}.py", stdin=raw)
                self.assertEqual(p.stdout, "", name)

    def test_missing_engine_blocks_only_the_flow(self):
        shutil.rmtree(self.scripts)
        self.assertEqual(self.bash("ls"), "")
        self.assertIn("witness-gate errored", self.bash(f"notebooklm ask 'q' -n {NB}"))
        self.assertIn("completeness-gate errored", self.write(self.home / "findings/r.md"))
        self.assertEqual(self.write(self.home / "notes.md"), "")


class ObserverSession(Sandbox):
    """Schema 1: a witness state with no evidence registry."""

    def test_methodology_then_cadence(self):
        ask = f"notebooklm ask 'q' -n {NB}"
        self.w("init", "--notebook", NB, "--question", "Q?", "--mode", "Report")
        self.assertIn("methodology not confirmed", self.bash(ask))
        self.w("loaded", "--notebook", NB)
        for _ in range(8):
            self.assertEqual(self.bash(ask), "")
        self.assertIn("8 Q&A questions since the last witness", self.bash(ask))
        self.assertIn("witness review DUE now", self.hook("witness-reinject", "Bash", {"command": ask}))

    def test_deliverable_waits_for_completeness(self):
        self.w("init", "--notebook", NB, "--question", "Q?", "--mode", "Report")
        self.w("checkpoint", "--notebook", NB, "--phase", "2")
        doc = self.home / "findings/r.md"
        self.assertIn("completeness is not certified", self.write(doc, f"**Notebook:** {NB}"))
        self.w("completeness", "--notebook", NB, "--result", "CLEAN", "--parts", "all")
        self.assertEqual(self.write(doc, f"**Notebook:** {NB}"), "")


class EvidenceFlow(Sandbox):
    """Schema 2: the evidence registry exists."""

    def test_only_the_flow_reaches_the_notebook(self):
        self.start_flow()
        self.assertIn("only ask path", self.bash(f"notebooklm ask 'q' -n {NB}"))
        self.assertIn("only ask path", self.bash(f"bash -c \"timeout 60 notebooklm ask 'q' -n {NB}\""))
        self.assertIn("--new", self.bash(f"notebooklm ask --new 'q' -n {NB}"))
        self.assertIn("configure", self.bash(f"notebooklm configure --persona x -n {NB}"))
        self.assertEqual(self.bash(f"notebooklm source list --json -n {NB}"), "")
        self.assertIn("RESEARCH_AGENT_HOME", self.bash(f"RESEARCH_AGENT_HOME=/x {self.cli_ev} flow status"))

    def test_registry_and_settings_are_protected(self):
        self.start_flow()
        reg = self.home / f"projects/research-agent/observability/evidence/{NB}/evidence-registry.json"
        self.assertTrue(reg.exists())
        self.assertIn("written only by the evidence CLI", self.write(reg, hook="witness-gate"))
        self.assertIn("settings write", self.write(self.home / ".claude/settings.json",
                                                   '{"env":{"WITNESS_GATE_OVERRIDE":"1"}}', "witness-gate"))

    def test_subagents_only_read(self):
        self.start_flow()
        self.assertIn("subagent", self.bash(f"{self.cli_ev} round open --phase 3A --purpose x --notebook {NB}",
                                            agent_id="a1"))
        self.assertEqual(self.bash(f"{self.cli_ev} flow status --notebook {NB}", agent_id="a1"), "")

    def test_ask_then_worker_manifest(self):
        self.start_flow()
        self.ev("round", "open", "--phase", "3A", "--purpose", "map storage")
        ask = f"{self.cli_ev} ask --question 'What lasts?' --notebook {NB}"
        self.assertEqual(self.bash(ask), "")
        self.assertIn("1 references", self.ev("ask", "--question", "What lasts?").stdout)
        self.assertIn("round 1 open (1/", self.hook("witness-reinject", "Bash", {"command": ask}))
        self.assertIn("--ask-job A1", self.ev("flow", "next").stdout)
        self.assertIn("RA2-WITNESS v1", self.ev("manifest", "build", "--ask-job", "A1").stdout)

        doc = self.home / "projects/research-agent/library/findings/t/r.md"
        text = f"**Notebook:** {NB}"
        self.assertIn("completeness is not certified", self.write(doc, text))
        self.assertIn("names no notebook", self.write(doc, "no id here"))
        self.assertIn("findings deliverable from the shell", self.bash(f"echo hi > {doc}"))

    def test_recorded_decision_to_end_unlocks_the_deliverable(self):
        self.start_flow()
        self.ev("round", "open", "--phase", "3A", "--purpose", "map storage")
        doc, text = self.home / "projects/research-agent/library/findings/t/r.md", f"**Notebook:** {NB}"
        self.assertIn("completeness is not certified", self.write(doc, text))
        self.ev("escalation", "raise", "--kind", "TERMINATE", "--note", "test")
        self.ev("escalation", "resolve", "E1", "--decision", "terminate", "--answer", "end it")
        self.assertEqual(self.write(doc, text), "")


if __name__ == "__main__":
    unittest.main()
