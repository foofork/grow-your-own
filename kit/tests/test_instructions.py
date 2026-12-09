"""Spec 01 scenarios (spec/01-instructions.md). One test per scenario.

Not here: S-01-7/8 (brief) and S-01-9/10 (ratchets) are outside this module's scope.
"""
from __future__ import annotations

import contextlib
import io
import json
import os

from helpers import RepoTest, sh
from grow import budgets, refs


class InstructionTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

    def write(self, files: dict[str, str], track: bool = True) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        if track:
            sh("git", "add", "-A", cwd=self.repo)

    def run_main(self, func, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = func(list(argv))
        return code, out.getvalue()

    def entry(self) -> None:
        self.write({"AGENTS.md": "# AGENTS\n\nFollow [the flow](docs/WORKFLOW.md#the-flow).\n",
                    "docs/WORKFLOW.md": "# Workflow\n\n## The flow\n\n1. Start.\n"})
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")


class ReferenceCheck(InstructionTest):
    def test_S_01_1_vendor_file_drifts(self):
        self.entry()
        (self.repo / "CLAUDE.md").unlink()
        self.write({"CLAUDE.md": "# my own rules\n"})
        code, out = self.run_main(refs.main)
        self.assertEqual(code, 1)
        self.assertIn("CLAUDE.md:1: not linked to AGENTS.md", out)

    def test_S_01_2_stale_command(self):
        self.entry()
        self.write({
            ".grow/budgets.json": json.dumps({"documents": {"AGENTS.md": 400, "docs/WORKFLOW.md": 3000},
                                              "routedDocuments": ["docs/WORKFLOW.md"]}),
            "scripts/tool.py": 'import sys\nif sys.argv[1] == "sync":\n    pass\n',
            "docs/WORKFLOW.md": "# Workflow\n\n## The flow\n\n1. Run `python3 scripts/tool.py sync --fast`.\n",
        })
        code, out = self.run_main(refs.main)
        self.assertEqual(code, 1)
        self.assertIn("docs/WORKFLOW.md:5: scripts/tool.py has no --fast", out)
        self.assertNotIn("subcommand", out)

    def test_S_01_3_placeholder_is_ignored(self):
        self.entry()
        self.write({"AGENTS.md": "# AGENTS\n\nFollow [the flow](docs/WORKFLOW.md#the-flow).\n\n"
                                 "Run `python3 scripts/<name>.py` for each tool.\n"})
        code, out = self.run_main(refs.main)
        self.assertEqual((code, out), (0, ""))


class Budgets(InstructionTest):
    def test_S_01_4_budget_exceeded(self):
        self.entry()
        self.write({"AGENTS.md": " ".join(["word"] * 401) + "\n",
                    ".grow/budgets.json": json.dumps({"documents": {"AGENTS.md": 400}})})
        code, out = self.run_main(budgets.main)
        self.assertEqual(code, 1)
        self.assertIn("AGENTS.md has 401 words, exceeds 400; route detail to its owning document", out)

    def test_S_01_5_hollow_routed_total(self):
        self.entry()
        self.write({"docs/A.md": "a\n", "docs/B.md": "b\n", ".grow/budgets.json": json.dumps({
            "documents": {"AGENTS.md": 400, "docs/A.md": 3000, "docs/B.md": 3000},
            "routedDocuments": ["docs/A.md", "docs/B.md"], "routedTotal": 6000})})
        code, out = self.run_main(budgets.main)
        self.assertEqual(code, 1)
        self.assertIn("routedTotal 6000 does not constrain", out)

    def test_S_01_6_unbudgeted_skill(self):
        self.entry()
        self.write({".agents/skills/ship/SKILL.md": "# Ship\n",
                    ".grow/budgets.json": json.dumps({"documents": {"AGENTS.md": 400}})}, track=False)
        code, out = self.run_main(budgets.main)
        self.assertEqual(code, 1)
        self.assertIn(".agents/skills/ship/SKILL.md has no documents entry", out)
