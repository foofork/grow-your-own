"""Scenarios S-05-1 ... S-05-8 (spec/05-ready.md)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import unittest

from helpers import KIT, RepoTest, sh

from grow import ready, scope

PY = sys.executable
SCOPE = {"units": {"search": ["src/search/**"], "api": ["src/api/**"]}, "global": ["package.json"]}


def py(code: str) -> list[str]:
    return [PY, "-c", code]


class ReadyTest(RepoTest):
    def setUp(self):
        super().setUp()
        self._cwd = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self._cwd)
        ready.KIT_DIR = KIT / "grow"
        super().tearDown()

    def setup_main(self, checks: list[dict], config: dict | None = None) -> None:
        files = {".grow/scope.json": json.dumps(SCOPE), ".grow/checks.json": json.dumps(checks),
                 "src/search/x.py": "x = 1\n", "src/api/y.py": "y = 1\n"}
        if config is not None:
            files[".grow/config.json"] = json.dumps(config)
        self.commit(self.repo, files, "setup")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)

    def branch(self, name: str, files: dict[str, str], start: str = "main") -> str:
        sh("git", "checkout", "-q", "-b", name, start, cwd=self.repo)
        tip = self.commit(self.repo, files, name)
        sh("git", "push", "-q", "origin", name, cwd=self.repo)
        return tip

    def run_cmd(self, module, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def remote_ref(self, ref: str) -> str:
        return sh("git", "ls-remote", str(self.remote), ref, cwd=self.repo)

    def test_S_05_1_unknown_path_fails_closed(self):
        self.setup_main([])
        self.branch("feature", {"tools/new.py": "print(1)\n"})
        code, out = self.run_cmd(scope, "main", "feature", "--json")
        result = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(result["scope"], "full")
        self.assertIn("unmapped path tools/new.py", result["reason"])

    def test_S_05_2_instructions_are_not_docs_only(self):
        self.setup_main([])
        self.branch("feature", {"AGENTS.md": "# Router\n"})
        _, out = self.run_cmd(scope, "main", "feature", "--json")
        self.assertNotEqual(json.loads(out)["scope"], "docs-only")
        _, out = self.run_cmd(scope, "main", "feature", "--json", "--paths", "docs/guide.md")
        self.assertEqual(json.loads(out)["scope"], "docs-only")  # contrast: plain Markdown is docs-only

    def test_S_05_3_report_all_failures(self):
        marker = self.tmp / "c-ran"
        self.setup_main([
            {"id": "A", "cmd": py("import sys; sys.exit('A broke in src/search/x.py')")},
            {"id": "B", "cmd": py("import sys; sys.exit('B broke')")},
            {"id": "C", "cmd": py(f"open({str(marker)!r}, 'w')"), "needs": ["A"]},
        ])
        self.branch("feature", {"src/search/x.py": "x = 2\n"})
        code, out = self.run_cmd(ready, "--no-push")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL A: A broke in src/search/x.py", out)
        self.assertIn("FAIL B: B broke", out)
        self.assertIn("NOT RUN C: needs A", out)
        self.assertFalse(marker.exists())

    def test_S_05_4_host_problem_is_not_a_verdict(self):
        self.setup_main([
            {"id": "missing", "cmd": ["grow-test-no-such-executable"]},
            {"id": "disk", "cmd": py("import sys; print('No space left on device'); sys.exit(2)")},
        ])
        self.branch("feature", {"src/api/y.py": "y = 2\n"})
        code, out = self.run_cmd(ready)
        self.assertEqual(code, 2, out)
        self.assertIn("HOST missing: cannot run grow-test-no-such-executable", out)
        self.assertIn("HOST disk: No space left on device", out)
        proofs = self.repo / ".git" / "grow" / "proofs"
        self.assertFalse(proofs.exists() and any(proofs.iterdir()))
        self.assertEqual(self.remote_ref("refs/proofs/*"), "")

    def test_S_05_5_nothing_runs_twice(self):
        counter = self.tmp / "runs"
        self.setup_main([{"id": "unit", "per": "unit", "units": ["*"],
                          "cmd": py(f"open({str(counter)!r}, 'a').write('{{unit}}\\n')")}])
        self.branch("feature", {"src/search/x.py": "x = 3\n"})
        code, out = self.run_cmd(ready, "--no-push")
        self.assertEqual(code, 0, out)
        self.assertEqual(counter.read_text().split(), ["search"])
        code, out = self.run_cmd(ready, "--no-push")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP unit:search", out)
        self.assertEqual(counter.read_text().split(), ["search"])

    def test_S_05_6_receipt_bound_to_runner(self):
        self.setup_main([{"id": "ok", "cmd": py("pass")}], {"toolchain": {"python": [PY, "--version"]}})
        tip = self.branch("feature", {"src/api/y.py": "y = 4\n"})
        code, out = self.run_cmd(ready)
        self.assertEqual(code, 0, out)
        self.assertIn(f"refs/proofs/{tip}", self.remote_ref(f"refs/proofs/{tip}"))
        copy = self.tmp / "kit-copy"
        shutil.copytree(KIT / "grow", copy, ignore=shutil.ignore_patterns("__pycache__"))
        ready.KIT_DIR = copy
        self.assertTrue(ready.validate_receipt(tip)["valid"])
        with open(copy / "ready.py", "a") as handle:
            handle.write("\n# changed\n")
        verdict = ready.validate_receipt(tip)
        self.assertFalse(verdict["valid"])
        self.assertEqual(verdict["reason"], "runner changed")

    def test_S_05_7_carry_forward_on_clean_main_merge(self):
        self.setup_main([{"id": "ok", "cmd": py("pass")}])
        x = self.branch("feature", {"src/api/y.py": "y = 5\n"})
        self.assertEqual(self.run_cmd(ready)[0], 0)
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.commit(self.repo, {"src/search/x.py": "x = 5\n"}, "main moves")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        sh("git", "checkout", "-q", "feature", cwd=self.repo)
        sh("git", "merge", "-q", "--no-edit", "main", cwd=self.repo)
        y = sh("git", "rev-parse", "HEAD", cwd=self.repo)
        verdict = ready.validate_receipt(y)
        self.assertTrue(verdict["valid"], verdict["reason"])
        self.assertEqual(verdict["receipt"]["carriedFrom"], x)
        self.assertEqual(verdict["receipt"]["head"], y)

    def test_S_05_8_bundle_conflict(self):
        self.setup_main([{"id": "ok", "cmd": py("pass")}])
        self.branch("A", {"src/search/x.py": "x = 'A'\n"})
        self.branch("B", {"src/search/x.py": "x = 'B'\n"}, start="main")
        code, out = self.run_cmd(ready, "--bundle", "A", "B", "--no-push")
        self.assertEqual(code, 1, out)
        self.assertIn("CONFLICT B with earlier bundle inputs: src/search/x.py", out)
        self.assertNotIn("PASS ok", out)


if __name__ == "__main__":
    unittest.main()
