"""Harness templates and safe process handling, using only fake tools."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

from helpers import RepoTest
from grow import common, harness


class HarnessTest(RepoTest):
    def tearDown(self):
        for child in list(harness._children.values()):
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        harness._children.clear()
        super().tearDown()

    def test_templates_are_arguments_and_prompt_is_stdin(self):
        fake = self.tmp / "fake.py"
        output = self.tmp / "output.json"
        brief = self.tmp / "brief.md"
        brief.write_text("Work from this brief.\n")
        fake.write_text("import json, os, pathlib, sys\n"
                        "pathlib.Path(sys.argv[1]).write_text(json.dumps([os.getcwd(), sys.stdin.read(), sys.argv[2:]]))\n")
        tool = {"name": "fake", "start": [sys.executable, str(fake), str(output), "{tree}",
                                           "{brief_file}", "{model}", "{effort}"], "limitPatterns": ["fake quota"]}
        model = "literal;$(unused)"
        adapter = harness.Adapter(tool, self.tmp / "agent.log")
        pid = adapter.start(str(self.repo), str(brief), model, "high")
        harness._children[pid].wait(timeout=5)
        self.assertFalse(adapter.alive(pid))
        result = json.loads(output.read_text())
        self.assertEqual(result, [str(self.repo.resolve()), brief.read_text(), [str(self.repo), str(brief), model, "high"]])
        self.assertTrue(adapter.limitReached("FAKE QUOTA"))
        self.assertFalse(adapter.limitReached("ordinary exit"))
        # A missing resume template uses start, and preserves the whole new prompt.
        pid = adapter.resume("package", str(brief), tree=str(self.repo), model=model)
        harness._children[pid].wait(timeout=5)

    def test_invalid_config_and_regex_refuse(self):
        path = self.repo / ".grow/models.json"
        path.parent.mkdir()
        for value in ([], [{"name": "fake", "start": "unsafe shell"}],
                      [{"name": "fake", "start": ["fake"], "limitPatterns": ["["]}],
                      [{"name": "fake", "start": ["fake", "{unknown}"]}]):
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                with self.assertRaises(common.GrowError):
                    harness.load_tools(str(self.repo))

    def test_shipped_examples_are_valid_data(self):
        tools = harness.load_tools(str(self.repo))
        self.assertEqual([tool["name"] for tool in tools], ["claude", "codex", "gemini"])
        self.assertTrue(all(tool["start"] and tool["resume"] for tool in tools))

    def test_unknown_pid_is_alive_and_reused_pid_is_not_signalled(self):
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertTrue(harness.alive(123456))
        with patch.object(harness, "alive", return_value=True), patch.object(harness, "process_identity", return_value="different"):
            with self.assertRaises(common.GrowError):
                harness.stop(123456, "original")


if __name__ == "__main__":
    unittest.main()
