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
TOPICS = {
    "readability": "Plain text storage keeps notes readable for many years without special software.",
    "indexes": "Search indexes can be rebuilt from the plain text files after a failure.",
    "size": "Compressed archives reduced the storage footprint by forty percent in the trial.",
    "backups": "Nightly backups restored every damaged notebook during the recovery exercise.",
}
SOURCE = "\n\n".join(TOPICS.values()) + "\n"
SID = "aaaaaaaa-0000-4000-8000-000000000001"
FAKE_CLI = '''#!{python}
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
log = Path(__file__).with_name("turns.json")
turns = json.loads(log.read_text()) if log.exists() else []
text = open(Path(__file__).with_name("source.txt")).read()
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
        cli.with_name("source.txt").write_text(SOURCE)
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


class ClosedPasses(Sandbox):
    """A passed item or thread stays closed; only failed, changed and new work goes to the next witness. Witnesses are
    simulated: their transcripts are written the way Claude Code writes them and go through the real recorder hook."""

    def registry(self):
        return json.loads((self.home / f"projects/research-agent/observability/evidence/{NB}/evidence-registry.json")
                          .read_text())

    def outstanding(self):
        return [m["manifest"] for m in self.registry()["flow"]["manifests"].values() if m["status"] == "OUTSTANDING"]

    def witness(self, answer):
        """Run one simulated witness on the one outstanding manifest; `answer(manifest)` gives its verdict fields.
        Returns (the brief it read, the recorded verdict)."""
        (m,) = self.outstanding()
        sha, n = m["sha"][:12], len(self.registry()["flow"]["verdicts"]) + 1
        shown = self.ev("manifest", "prompt", sha).stdout
        prompt = shown[shown.index("RA2-WITNESS v1"):].rstrip("\n")
        agent, session = f"a{n:016x}", "5e551011-0000-4000-8000-000000000001"
        root = self.home / ".claude/projects/-t"
        side = root / session / "subagents" / f"agent-{agent}.jsonl"
        side.parent.mkdir(parents=True, exist_ok=True)
        base = {"isSidechain": True, "agentId": agent, "sessionId": session, "cwd": str(self.home),
                "timestamp": "2026-12-29T12:00:00.000Z"}
        recs = [dict(base, type="user", message={"role": "user", "content": prompt})]
        pages, k = [], 1
        while True:
            p = self.ev("brief", "--manifest", sha, "--page", str(k), ok=False)
            if p.returncode:
                break
            pages.append((f"python3 {self.scripts}/evidence.py brief --manifest {sha} --page {k}", p.stdout))
            k += 1
        self.assertTrue(pages)
        calls = [(f"python3 {self.scripts}/evidence.py recheck --manifest {sha}",
                  self.ev("recheck", "--manifest", sha).stdout)] + pages
        for i, (cmd, out) in enumerate(calls):
            recs.append(dict(base, type="assistant", message={"role": "assistant", "model": "claude-opus-5-6", "content": [
                {"type": "tool_use", "id": f"t{n}_{i}", "name": "Bash", "input": {"command": cmd}}]}))
            recs.append(dict(base, type="user", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"t{n}_{i}", "content": out}]}))
        final = json.dumps({"manifest_sha": m["sha"], "nonce": m["nonce"], "role": m["role"], "rules": [], **answer(m)})
        recs.append(dict(base, type="assistant", message={"role": "assistant", "model": "claude-opus-5-6",
                         "stop_reason": "end_turn", "content": [{"type": "text", "text": final}]}))
        side.write_text("".join(json.dumps(r) + "\n" for r in recs))
        side.with_name(f"agent-{agent}.meta.json").write_text(json.dumps({"agentType": "Explore", "toolUseId": f"s{n}"}))
        parent = root / f"{session}.jsonl"
        with parent.open("a") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"s{n}", "name": "Agent",
                 "input": {"description": "witness", "subagent_type": "Explore", "prompt": prompt}}]}}) + "\n")
        p = self.run_file(self.home / ".claude/hooks/research-verdict-recorder.py", stdin=json.dumps({
            "hook_event_name": "SubagentStop", "agent_type": "Explore", "agent_id": agent, "session_id": session,
            "transcript_path": str(parent), "agent_transcript_path": str(side), "last_assistant_message": final}))
        verdict = self.registry()["flow"]["verdicts"].get(f"V{n}")
        self.assertIsNotNone(verdict, p.stdout + p.stderr)
        self.assertIsNone(verdict["refused"], verdict["refused"])
        return "".join(x[1] for x in pages), verdict

    @staticmethod
    def items(m, fail=()):
        return [{"id": iid, "hash": h, "verdict": "FAIL" if iid in fail else "PASS",
                 **({"reason": "OVERSTATED", "severity": "major", "evidence": EVIDENCE} if iid in fail else {})}
                for key in m["scope"] for iid, h in m["scope"][key].items()]

    def threads(self, fail=(), only=TOPICS):
        return [{"label": t, "verdict": "FAIL" if t in fail else "PASS",
                 **({"reason": "OVERSTATED", "evidence": EVIDENCE} if t in fail else {})} for t in only]

    def to_first_judging_exit(self):
        """One claim per topic, a mapped territory, every thread backed, and the judging exit built."""
        self.start_flow()
        self.ev("round", "open", "--phase", "3A", "--purpose", "map storage")
        self.claims = {}
        for topic, quote in TOPICS.items():
            self.claims[topic] = self.claim(quote)
        self.ev("round", "close")
        self.ev("manifest", "build", "--round", "1", "--full")
        self.witness(lambda m: {"items": self.items(m)})
        self.ev("phase", "exit-request", "--phase", "3A")
        self.witness(lambda m: {"items": [], "territory": {"proposed_additions": [], "threads": [
            {"label": t, "status": "OPEN", "substance": [{"sid": SID, "find": q}]} for t, q in TOPICS.items()]}})
        for topic, cid in self.claims.items():
            self.back(topic, cid)
        self.ev("phase", "exit-request", "--phase", "3A")

    def claim(self, quote, text=None):
        before = set(self.registry()["claims"])
        self.ev("claim", "add", "--kind", "ASSERTION", "--text", text or quote, "--sid", SID, "--find", quote,
                "--round", "1")
        (cid,) = set(self.registry()["claims"]) - before
        self.ev("claim", "grade", cid, "SUPPORTED")
        return cid

    def back(self, topic, cid):
        self.ev("territory", "propose", "--phase", "3A", "--label", topic, "--status", "COVERED", "--claims", cid)

    def exit_with(self, fail):
        return self.witness(lambda m: {"items": self.items(m), "territory": {
            "threads": self.threads(fail), "proposed_additions": []}})

    def test_only_the_failed_thread_is_judged_again(self):
        self.to_first_judging_exit()
        _, first = self.exit_with(fail=["backups"])
        self.assertEqual(first["result"], "FAIL")
        self.ev("round", "open", "--phase", "3A", "--purpose", "chase: backups")
        quote = TOPICS["backups"]
        before = set(self.registry()["claims"])
        self.ev("claim", "add", "--kind", "ASSERTION", "--text", "Nightly backups restored every damaged notebook in the "
                "recovery exercise.", "--sid", SID, "--find", quote, "--round", "2")
        (cid,) = set(self.registry()["claims"]) - before
        self.ev("claim", "grade", cid, "SUPPORTED")
        self.ev("round", "close")
        self.ev("manifest", "build", "--round", "2", "--full")
        self.witness(lambda m: {"items": self.items(m)})
        self.back("backups", cid)
        self.ev("phase", "exit-request", "--phase", "3A")
        (m,) = self.outstanding()
        self.assertEqual(sorted(m["closed_threads"]), ["indexes", "readability", "size"])

        # A strict second witness fails the three passed threads again. Only its verdict on "backups" counts.
        brief, second = self.exit_with(fail=["indexes", "readability", "size"])
        self.assertIn("Do not judge", brief)
        self.assertEqual({t: o["outcome"] for t, o in second["threads"].items()}, dict.fromkeys(TOPICS, "PASS"))
        self.assertEqual(sorted(o["thread"] for o in second["logged"] if o["outcome"] == "CLOSED"),
                         ["indexes", "readability", "size"])
        self.assertEqual(second["result"], "PASS")
        self.assertEqual(self.registry()["flow"]["phases"]["3A"]["status"], "CLOSED")

    def closed(self, change="pass"):
        """The closed threads the next exit would carry, after running `change` on an in-memory copy of the registry."""
        probe = self.home / "probe.py"
        probe.write_text(
            "import copy, json, sys\nsys.path.insert(0, sys.argv[1])\nimport evidence_store as st, evidence_territory as "
            "tt, witness_state as ws\nreg = st.Registry.load(ws.registry_root(sys.argv[2]))\nv = reg.flow['verdicts']\n"
            "last = max(v, key=lambda k: int(k[1:]))\n"
            + change + "\nprint(json.dumps(sorted(tt.closed_threads(reg, '3A'))))\n")
        out = self.run_file(probe, str(self.scripts), NB)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_changed_backing_is_judged_again(self):
        self.to_first_judging_exit()
        self.exit_with(fail=["backups"])
        self.assertEqual(self.closed(), ["indexes", "readability", "size"])
        self.ev("claim", "grade", self.claims["size"], "SUPPORTED-PARAPHRASE", "--unlock")
        self.assertEqual(self.closed(), ["indexes", "readability"])

    def test_changed_sources_are_judged_again(self):
        self.to_first_judging_exit()
        self.exit_with(fail=["backups"])
        self.assertEqual(self.closed("reg.data['corpus']['stable_content_sha'] = 'changed'\n"
                                     "assert reg.corpus_pin['stable_content_sha'] == 'changed'"), [])

    def test_a_pass_on_backing_edited_under_the_witness_does_not_close(self):
        self.to_first_judging_exit()

        def edit_then_pass(m):
            self.ev("claim", "grade", self.claims["size"], "SUPPORTED-PARAPHRASE", "--unlock")
            return {"items": self.items(m), "territory": {"threads": self.threads(), "proposed_additions": []}}
        _, v = self.witness(edit_then_pass)
        self.assertEqual(v["threads"]["size"]["outcome"], "PASS")
        self.assertIsNone(v["threads"]["size"]["basis"])
        self.assertIsNotNone(v["threads"]["indexes"]["basis"])
        self.assertEqual(v["result"], "FAIL")
        self.assertNotEqual((self.registry()["flow"]["phases"].get("3A") or {}).get("status"), "CLOSED")

    def test_reopening_the_phase_judges_everything_again(self):
        self.to_first_judging_exit()
        self.exit_with(fail=[])
        self.assertEqual(self.closed(), sorted(TOPICS))
        self.ev("phase", "reopen", "--phase", "3A", "--reason", "closed thin")
        self.assertEqual(self.closed(), [])

    def test_a_sibling_witness_fail_outweighs_a_later_pass(self):
        self.to_first_judging_exit()
        self.exit_with(fail=["backups"])
        self.assertEqual(self.closed("v['V99'] = copy.deepcopy(v[last])\nv[last]['threads']['size']['outcome'] = 'FAIL'"),
                         ["indexes", "readability"])

    def test_locked_item_reopens_only_on_a_contradiction(self):
        self.to_first_judging_exit()
        cid = self.claims["size"]
        h = self.registry()["claims"][cid]["hash"]

        def disputing(reason):
            return lambda m: {"items": [], "territory": {"threads": self.threads(fail=["backups"]),
                                                         "proposed_additions": []},
                              "lock_disputes": [{"id": cid, "hash": h, "reason": reason, "evidence": EVIDENCE,
                                                 "note": "thin"}]}
        _, v = self.witness(disputing("VAGUE"))
        self.assertIn("LOCK-PINNED", [o["outcome"] for o in v["logged"]])
        self.assertEqual(self.registry()["flow"].get("escalations") or {}, {})

    def test_contradiction_still_raises_a_dispute(self):
        self.contradiction("MISATTRIBUTED")

    def test_missed_corpus_hit_still_raises_a_dispute(self):
        self.contradiction("NEEDLE-INADEQUATE")

    def contradiction(self, reason):
        self.to_first_judging_exit()
        cid = self.claims["size"]
        h = self.registry()["claims"][cid]["hash"]
        _, v = self.witness(lambda m: {"items": [], "territory": {"threads": self.threads(), "proposed_additions": []},
                                       "lock_disputes": [{"id": cid, "hash": h, "reason": reason,
                                                          "evidence": EVIDENCE, "note": "wrong source"}]})
        self.assertIn("LOCK-DISPUTE", [o["outcome"] for o in v["logged"]])
        self.assertIn("LOCK_DISPUTE", json.dumps(self.registry()["flow"]["escalations"]))


EVIDENCE = {"segments": [{"sid": SID, "find": TOPICS["size"], "occurrence": 1}]}


if __name__ == "__main__":
    unittest.main()
