"""Scenarios S-01-7 … S-01-10 (spec/01-instructions.md): the startup brief and ratchets."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time

from helpers import RepoTest, sh

from grow import brief, claims, ratchets

FLOW = "# Agents\n\nFollow [the flow](docs/WORKFLOW.md#the-flow).\n"


class BriefTest(RepoTest):
    def setUp(self):
        super().setUp()
        os.environ["GROW_MACHINE"] = "m-aaaaaaaaaaaa"

    def setup_repo(self, steps: list[int], budgets: dict, config: dict | None = None) -> None:
        adoption = {"steps": {str(s): {"state": "done"} for s in steps}}
        files = {"AGENTS.md": FLOW, ".grow/adoption.json": json.dumps(adoption),
                 ".grow/budgets.json": json.dumps(budgets)}
        if config:
            files[".grow/config.json"] = json.dumps(config)
        self.commit(self.repo, files, "adopt")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)

    def claim(self, claim_id: str, note: str) -> None:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = claims.main(["claim", claim_id, "--branch", claim_id, "--note", note], cwd=str(self.repo))
        self.assertEqual(code, 0)

    def run_brief(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = brief.main(list(argv), cwd=str(self.repo))
        return code, out.getvalue()

    def test_S_01_7_brief_survives_a_dead_network(self):
        hang = [sys.executable, "-c", "import time; time.sleep(30)"]
        self.setup_repo([1, 4, 8], {"sessionWords": 275, "entries": 3, "entryWords": 24, "networkSeconds": 2},
                        {"attentionCommand": hang})
        self.claim("search", "search timeouts")
        # The remote now accepts the connection and never answers: every fetch must hit the deadline.
        sh("git", "config", "protocol.ext.allow", "always", cwd=self.repo)
        sh("git", "remote", "set-url", "origin", "ext::sleep 30", cwd=self.repo)
        (self.repo / "scratch.txt").write_text("dirty\n")

        started = time.monotonic()
        code, out = self.run_brief()
        elapsed = time.monotonic() - started

        self.assertEqual(code, 0, out)
        self.assertLessEqual(elapsed, 2 + 1, out)
        lines = out.splitlines()
        self.assertEqual(lines[0], "flow: docs/WORKFLOW.md#the-flow (follow it from step 1)")
        self.assertEqual(lines[1], "branch: main, dirty entries: 1")
        self.assertIn("claims: 1 total, 1 held here, 0 silent over 60 min, 0 unanswered nudges", lines)
        self.assertIn("- held search (search): search timeouts", lines)
        self.assertEqual([x for x in lines if x.startswith("unavailable: ")],
                         ["unavailable: claims", "unavailable: queue"])
        self.assertFalse(any("queue requests" in x for x in lines))

    def test_S_01_8_brief_stays_in_budget(self):
        self.setup_repo([1, 4], {"sessionWords": 275, "entries": 20, "entryWords": 24, "networkSeconds": 10})
        note = " ".join(f"word{n}" for n in range(18))
        for n in range(20):
            self.claim(f"pkg-{n:02d}", note)

        code, full = self.run_brief("--full")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(full.split()), 400)

        code, out = self.run_brief()
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.split()), 275)
        self.assertTrue(out.rstrip().endswith("grow.py brief --full"), out)
        self.assertTrue(out.startswith("flow: "))

    def test_brief_omits_parts_not_adopted(self):
        self.setup_repo([1, 2], {"networkSeconds": 2})
        code, out = self.run_brief()
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 2, out)


class RatchetTest(RepoTest):
    BASELINE = ".grow/ratchets/todo.json"

    def setUp(self):
        super().setUp()
        config = {"ratchets": [{"name": "todo", "baseline": self.BASELINE, "pattern": r"\bTODO\b",
                                "include": ["src/*"]}]}
        self.commit(self.repo, {".grow/ratchets.json": json.dumps(config),
                                self.BASELINE: json.dumps({"src/a.py": 5}),
                                "src/a.py": self.source(5, 20)}, "ratchet")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        sh("git", "checkout", "-q", "-b", "work", cwd=self.repo)

    @staticmethod
    def source(todos: int, plain: int) -> str:
        return "".join(f"x{n} = {n}  # TODO tidy\n" for n in range(todos)) + \
            "".join(f"y{n} = {n}\n" for n in range(plain))

    def check(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ratchets.main(["check", *argv], cwd=str(self.repo))
        return code, out.getvalue()

    def baseline(self) -> dict:
        return json.loads((self.repo / self.BASELINE).read_text())

    def test_S_01_9_ratchet_slack(self):
        self.commit(self.repo, {"src/a.py": self.source(3, 20)}, "fix two")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("src/a.py baseline 5 exceeds actual 3 (slack)", out)
        self.assertEqual(self.baseline(), {"src/a.py": 5})

        code, out = self.check("--tighten")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.baseline(), {"src/a.py": 3})

    def test_S_01_10_unapproved_baseline_increase(self):
        # A note already on the base cannot approve the increase.
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.commit(self.repo, {"notes/2026-12-01-old.md": "# Old\n\n## Baseline increases\n- src/a.py: old\n"})
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        sh("git", "checkout", "-q", "-B", "work", "main", cwd=self.repo)

        self.commit(self.repo, {"src/a.py": self.source(6, 20), self.BASELINE: json.dumps({"src/a.py": 6})},
                    "one more TODO")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("baseline for src/a.py rose from 5 to 6", out)

        self.commit(self.repo, {"notes/2026-12-09-work.md": "# Work\n\n## Baseline increases\n- src/b.py: other\n"})
        self.assertEqual(self.check()[0], 1)

        self.commit(self.repo, {"notes/2026-12-09-work.md":
                                "# Work\n\n## Baseline increases\n- src/a.py: generated parser keeps its markers\n"})
        code, out = self.check()
        self.assertEqual(code, 0, out)

    def test_ratchet_new_file_and_rename(self):
        sh("git", "mv", "src/a.py", "src/c.py", cwd=self.repo)
        self.commit(self.repo, {"src/new.py": self.source(1, 3)}, "rename and add")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("src/new.py is new or rewritten", out)
        self.assertNotIn("src/c.py", out)  # the rename carried the key

        self.assertEqual(self.check("--base", "no-such-ref")[0], 1)
