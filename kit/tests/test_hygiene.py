"""Spec 02 scenarios (spec/02-hygiene.md). One test per scenario."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess

from helpers import KIT, RepoTest, sh
from grow import guards, hooks
from grow.common import make_record

HOME = "/Users/" + "alex/"  # split so this file does not trip its own guard
PRIVATE_IP = "192.168" + ".1.10"


class HygieneTest(RepoTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        os.environ["GROW_CLI"] = str(KIT / "grow.py")
        os.environ.pop("GROW_HOOKS", None)
        os.environ["GROW_DENYLIST"] = str(self.tmp / "denylist")

    def run_main(self, func, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = func(list(argv))
        return code, out.getvalue()

    def git(self, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, input=input)

    def stage(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        sh("git", "add", "-A", cwd=self.repo)

    def snapshot(self) -> dict[str, str]:
        state = {}
        for path in sorted(self.tmp.rglob("*")):
            if path.is_file() and "objects" not in path.parts and path.name != "index":
                state[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state


class HookInstaller(HygieneTest):
    def test_S_02_1_existing_hook_manager_kept(self):
        (self.repo / ".husky" / "_").mkdir(parents=True)
        (self.repo / ".husky" / "pre-commit").write_text("npm test\n")
        sh("git", "config", "core.hooksPath", ".husky/_", cwd=self.repo)
        self.run_main(hooks.main, "install")
        self.assertEqual(sh("git", "config", "core.hooksPath", cwd=self.repo), ".husky/_")
        text = (self.repo / ".husky" / "pre-commit").read_text()
        self.assertTrue(text.startswith("npm test\n"))
        self.assertIn('.grow/hooks/pre-commit "$@"', text)
        self.assertTrue((self.repo / ".grow" / "hooks" / "pre-commit").is_file())

    def test_S_02_2_idempotent_install(self):
        code, _ = self.run_main(hooks.main, "install")
        self.assertEqual(code, 0)
        before = self.snapshot()
        code, _ = self.run_main(hooks.main, "install")
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), before)

    def test_S_02_3_home_path_in_code(self):
        self.run_main(hooks.main, "install")
        self.stage({"src/app.py": f'ROOT = "{HOME}project"\n'})
        proc = self.git("commit", "-m", "add app")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("src/app.py:1: home-path", proc.stdout + proc.stderr)


class PathGuard(HygieneTest):
    def test_S_02_4_denylist_hit_is_not_echoed(self):
        (self.tmp / "denylist").write_text("# private terms\nacme-internal\n")
        self.stage({"docs/notes.md": "Intro\nSee the ACME-Internal wiki.\n"})
        code, out = self.run_main(guards.main_paths, "--staged")
        self.assertEqual(code, 1)
        self.assertIn("docs/notes.md:2: denylisted", out)
        self.assertNotIn("acme-internal", out.lower())

    def test_S_02_5_reviewed_exception(self):
        self.stage({"docs/net.md": f"Example: {PRIVATE_IP}\n",
                    ".grow/allow.json": json.dumps([{"path": "docs/net.md", "kind": "private-address",
                                                     "reason": "2026-01-02 example range"}])})
        code, out = self.run_main(guards.main_paths, "--root", "docs")
        self.assertEqual((code, out), (0, ""))
        (self.repo / ".grow" / "allow.json").write_text("[]")
        code, out = self.run_main(guards.main_paths, "--root", "docs")  # cached hit, no allow entry
        self.assertEqual(code, 1)
        self.assertIn("docs/net.md:1: private-address", out)


class MessageGuard(HygieneTest):
    def test_S_02_6_attribution_blocked(self):
        self.stage({".grow/config.json": json.dumps({"attributionPolicy": "none"})})
        self.run_main(hooks.main, "install")
        message = "Add config\n\nCo-authored-by: Copilot <copilot@example.invalid>\n"
        proc = self.git("commit", "-F", "-", input=message)
        out = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("commit message: attribution", out)
        for kind in ("home-path", "private-address", "denylisted", "remote-url", "secret"):
            self.assertNotIn(kind, out)
        self.assertNotIn("copilot@", out)


class PrePush(HygieneTest):
    def test_S_02_7_record_ref_push_is_cheap(self):
        # Main's history holds a guard hit that predates the hooks; a record push must not rescan it.
        self.commit(self.repo, {"old.md": f"legacy {HOME}x\n"}, "legacy")
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.run_main(hooks.main, "install")
        main = sh("git", "rev-parse", "origin/main", cwd=self.repo)
        claim = make_record({"claim": "item-1", "machine": "m-test00000001"}, main, cwd=str(self.repo))
        sh("git", "update-ref", "refs/claims/item-1", claim, cwd=self.repo)
        proc = self.git("push", "origin", "refs/claims/item-1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # The message itself is scanned.
        (self.tmp / "denylist").write_text("acme-internal\n")
        bad = make_record({"claim": "item-2", "note": "acme-internal"}, main, cwd=str(self.repo))
        sh("git", "update-ref", "refs/claims/item-2", bad, cwd=self.repo)
        proc = self.git("push", "origin", "refs/claims/item-2")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("denylisted", proc.stdout + proc.stderr)
        # An ordinary branch carrying the same history is scanned in full.
        sh("git", "checkout", "-q", "-b", "feature", cwd=self.repo)
        os.environ["GROW_HOOKS"] = "0"  # commit past pre-commit to exercise pre-push
        self.commit(self.repo, {"new.md": f"{HOME}y\n"}, "new")
        del os.environ["GROW_HOOKS"]
        proc = self.git("push", "origin", "feature")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("new.md:1: home-path", proc.stdout + proc.stderr)
