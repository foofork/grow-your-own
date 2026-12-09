import json
import os
import subprocess
import sys

from helpers import KIT, RepoTest

GROW = [sys.executable, str(KIT / "grow.py")]


def run(*args, cwd):
    return subprocess.run([*GROW, *args], cwd=cwd, capture_output=True, text=True)


def snapshot(path):
    return sorted(str(p.relative_to(path)) for p in path.rglob("*") if ".git" not in p.parts)


class Bootstrap(RepoTest):
    def test_dry_run_changes_nothing(self):
        before = snapshot(self.repo)
        out = run("bootstrap", str(self.repo), "--dry-run", cwd=self.repo)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Would do:", out.stdout)
        self.assertEqual(snapshot(self.repo), before)

    def test_sets_up_and_is_idempotent(self):
        out = run("bootstrap", str(self.repo), "--no-hooks", cwd=self.repo)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.repo / "AGENTS.md").exists())
        self.assertEqual(os.readlink(self.repo / "CLAUDE.md"), "AGENTS.md")
        self.assertTrue((self.repo / "scripts" / "grow" / "common.py").exists())
        config = json.loads((self.repo / ".grow" / "config.json").read_text())
        self.assertEqual(config["attributionPolicy"], "none")
        self.assertNotIn("CHANGE-ME", config["repoSalt"])
        self.assertIn(".grow/private/", (self.repo / ".gitignore").read_text())
        before = snapshot(self.repo)
        again = run("bootstrap", str(self.repo), "--no-hooks", cwd=self.repo)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("  nothing", again.stdout)
        self.assertEqual(snapshot(self.repo), before)
        # the copied kit runs from its new home
        help_ = subprocess.run([sys.executable, str(self.repo / "scripts" / "grow.py"), "help"],
                               capture_output=True, text=True)
        self.assertEqual(help_.returncode, 0, help_.stderr)

    def test_existing_config_key_kept(self):
        (self.repo / ".grow").mkdir()
        (self.repo / ".grow" / "config.json").write_text(json.dumps({"silenceMinutes": 30}))
        run("bootstrap", str(self.repo), "--no-hooks", cwd=self.repo)
        config = json.loads((self.repo / ".grow" / "config.json").read_text())
        self.assertEqual(config["silenceMinutes"], 30)
        self.assertEqual(config["gatherCap"], 3)

    def test_regular_vendor_file_refused(self):
        (self.repo / "CLAUDE.md").write_text("old instructions\n")
        out = run("bootstrap", str(self.repo), "--no-hooks", cwd=self.repo)
        self.assertEqual(out.returncode, 1)
        self.assertIn("CLAUDE.md is a regular file", out.stderr)
        self.assertEqual((self.repo / "CLAUDE.md").read_text(), "old instructions\n")
        self.assertFalse((self.repo / ".grow").exists())  # nothing written before refusing
